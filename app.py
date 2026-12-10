import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import tkinter as tk
from datetime import datetime

from pathlib import Path
from tkinter import filedialog


import geopandas as gpd
from flask import Flask, Response, jsonify, request, send_from_directory
from waitress import serve

if getattr(sys, "frozen", False):
    # Keep writable files beside the executable and bundled assets in PyInstaller's directory.
    ROOT = Path(sys.executable).resolve().parent
    ASSET_ROOT = Path(getattr(sys, "_MEIPASS", ROOT))
else:
    ROOT = Path(__file__).resolve().parent
    ASSET_ROOT = ROOT
DATA_ROOT = Path(r"\\lidar\lds\OREGON LIDAR CONSORTIUM PROJECT DATA")
DB_DIRECTORY = ROOT / "db"
AUTOMATIC_PATHS_FILE = DB_DIRECTORY / "automatic_paths.json"
CUSTOM_PATHS_FILE = DB_DIRECTORY / "custom_paths.json"
BOUNDARY_DATA_FILE = DB_DIRECTORY / "boundaries.json"
LOG_DIRECTORY = ROOT / "logs"
ERROR_LOG_FILE = LOG_DIRECTORY / "location_errors.jsonl"
ERROR_LOG_LOCK = threading.Lock()
PATH_RECORDS = []
CUSTOM_RECORDS = {}
LAYERS_BY_ID = {}
BOUNDARY_DATASETS_BY_ID = {}
TILE_PROPERTY = "__viewer_tile_id"
TILE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
TILE_FIELD_PRIORITIES =     priorities = ("tile", "las_id","tile_id","name_0_75", "name_0_375", "text", "qquadtile", "tilekey", "tile_num", "quad")
AUXILIARY_NAME_PATTERN = re.compile(r"photo|ortho", re.IGNORECASE)
VECTOR_DIRECTORY_NAMES = {"vector", "vectors"}
SKIPPED_DIRECTORY_NAMES = {"points", "rasters"}
LAZ_SUFFIXES = {".laz", ".las"}
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 2_000_000


def append_error_log(record):
    try:
        with ERROR_LOG_LOCK:
            with ERROR_LOG_FILE.open("a", encoding="utf-8") as log_file:
                log_file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as log_error:
        print(f"Could not write error log {ERROR_LOG_FILE}: {log_error}")


def log_location_error(location_name, source_path, operation, error):
    append_error_log(
        {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "location": location_name,
            "path": str(source_path),
            "operation": operation,
            "error": str(error),
        }
    )
    print(f"Location read error [{location_name}] during {operation}: {error} (path: {source_path})")


def raise_walk_error(error):
    raise error


def is_matching_shapefile(filename):
    folded_name = filename.casefold()
    return (
        folded_name.endswith(".shp")
        and ("_075_" in folded_name or "_0_75_" in folded_name)
        and not AUXILIARY_NAME_PATTERN.search(filename)
    )


def find_location_vectors(location):
    vector_folders = set()
    matching_shapefiles = set()
    for current_dir, directories, filenames in os.walk(location, onerror=raise_walk_error):
        directories[:] = [
            directory
            for directory in directories
            if directory.casefold() not in SKIPPED_DIRECTORY_NAMES
        ]
        current_path = Path(current_dir)
        inside_vector_folder = any(
            current_path == folder or folder in current_path.parents
            for folder in vector_folders
        )
        if inside_vector_folder:
            matching_shapefiles.update(
                current_path / filename
                for filename in filenames
                if is_matching_shapefile(filename)
            )
        else:
            vector_folders.update(
                current_path / directory
                for directory in directories
                if directory.casefold() in VECTOR_DIRECTORY_NAMES
            )
    return vector_folders, sorted(matching_shapefiles, key=lambda path: str(path).casefold())


def derive_layer_names(location, shapefiles):
    if len(shapefiles) == 1:
        return {shapefiles[0]: location.name}

    common_parent = Path(os.path.commonpath([str(path.parent) for path in shapefiles]))
    names = {}
    used_names = set()
    for index, shapefile in enumerate(shapefiles, start=1):
        relative_parent = shapefile.parent.relative_to(common_parent)
        name = relative_parent.parts[0] if relative_parent.parts else shapefile.stem
        if name.casefold() in used_names:
            name = f"{name} - {shapefile.stem}"
        if name.casefold() in used_names:
            name = f"{name} - {index}"
        used_names.add(name.casefold())
        names[shapefile] = name
    return names


def automatic_scan():
    records = []
    matched_custom_locations = set()

    try:
        locations = sorted((path for path in DATA_ROOT.iterdir() if path.is_dir()),key=lambda path: path.name.casefold(),)
    except OSError as error:
        raise RuntimeError(f"Could not discover automatic paths under {DATA_ROOT}: {error}") from error

    for location in locations:
        location_key = location.name.casefold()
        location_custom_records = CUSTOM_RECORDS.get(location_key, [])
        if location_custom_records:
            matched_custom_locations.add(location_key)
            for custom_record in location_custom_records:
                shapefile_path = Path(custom_record["vectors_path"])
                points_path = custom_record["points_path"]
                if points_path:
                    points_directory = Path(points_path)
                    try:
                        has_point_clouds = validate_points_folder(points_directory)
                        if not has_point_clouds:
                            raise ValueError(
                                f"Custom POINTS directory contains no LAS/LAZ files: {points_directory}"
                            )
                    except OSError as error:
                        log_location_error(
                            location.name,
                            points_directory,
                            "validate custom POINTS directory",
                            error,
                        )
                else:
                    detected_points_path = points_folder_for_shapefile(location, shapefile_path)
                    points_path = str(detected_points_path) if detected_points_path else ""

                records.append(
                    {
                        "location_id": custom_record["location_id"],
                        "layer_name": custom_record["layer_name"] or custom_record["location_id"],
                        "vectors_path": str(shapefile_path),
                        "points_path": str(points_path),
                        "tile_field": custom_record["tile_field"],
                    }
                )
            continue

        try:
            _, shapefiles = find_location_vectors(location)
        except OSError as error:
            log_location_error(location.name, location, "inspect vector folders", error)
            raise RuntimeError(f"Could not discover automatic paths for {location}: {error}") from error

        if not shapefiles:
            log_location_error(location.name, location, "discover shapefiles", "No usable shapefiles found.")
            continue

        layer_names = derive_layer_names(location, shapefiles)
        for shapefile_path in shapefiles:
            points_path = points_folder_for_shapefile(location, shapefile_path)
            if not points_path:
                points_path = ""
            records.append(
                {
                    "location_id": location.name,
                    "layer_name": layer_names[shapefile_path],
                    "vectors_path": str(shapefile_path),
                    "points_path": str(points_path),
                    "tile_field": "",
                }
            )
    return records


def read_path_records(path):
    try:
        with path.open("r", encoding="utf-8") as path_file:
            records = json.load(path_file)
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not read path database {path}: {error}") from error

    if not isinstance(records, list):
        raise ValueError(f"Path database {path} must contain a JSON array.")

    required_fields = {"location_id", "layer_name", "vectors_path", "points_path", "tile_field"}
    for index, record in enumerate(records):
        if not isinstance(record, dict) or set(record) != required_fields:
            raise ValueError(
                f"Entry {index + 1} in {path} must contain location_id, layer_name, "
                "vectors_path, points_path, and tile_field."
            )
        if (
            not isinstance(record["location_id"], str)
            or not record["location_id"].strip()
            or Path(record["location_id"]).name != record["location_id"]
            or record["location_id"] in {".", ".."}
            or not isinstance(record["layer_name"], str)
            or not record["layer_name"].strip()
            or not isinstance(record["vectors_path"], str)
            or not isinstance(record["points_path"], str)
            or not isinstance(record["tile_field"], str)
        ):
            raise ValueError(f"Entry {index + 1} in {path} contains invalid path data.")
    return records


def read_custom_path_records():
    global CUSTOM_RECORDS
    CUSTOM_RECORDS = {}
    if not CUSTOM_PATHS_FILE.exists():
        return
    try:
        with CUSTOM_PATHS_FILE.open("r", encoding="utf-8") as path_file:
            records = json.load(path_file)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not read custom paths database {CUSTOM_PATHS_FILE}: {error}") from error

    if not isinstance(records, list):
        raise ValueError(f"Custom paths database {CUSTOM_PATHS_FILE} must contain a JSON array.")

    required_fields = {"location_id", "vectors_path"}
    allowed_fields = required_fields | {"layer_name", "points_path", "tile_field"}
    for index, record in enumerate(records):
        if (not isinstance(record, dict) or not required_fields.issubset(record) or not set(record).issubset(allowed_fields)):
            raise ValueError(
                f"Entry {index + 1} in {CUSTOM_PATHS_FILE} must contain location_id and vectors_path, "
                "and may optionally include layer_name, points_path, and tile_field."
            )
        location_id = record["location_id"]
        vectors_path = record["vectors_path"]
        if Path(vectors_path).suffix.casefold() != ".shp":
            log_location_error(location_id, vectors_path, "validate custom shapefile path", "Custom vectors_path must be a .shp file.")
            continue

        record['layer_name'] = record.get("layer_name", "")
        record['points_path'] = record.get("points_path", "")
        record['tile_field'] = record.get("tile_field", "")
        CUSTOM_RECORDS.setdefault(record["location_id"].casefold(), []).append(record)


def write_path_records(path, records):
    with path.open("w", encoding="utf-8") as path_file:
        json.dump(records, path_file, ensure_ascii=False, indent=2)
        path_file.write("\n")


def validate_paths(records, path):
    for index, record in enumerate(records):
        shapefile_path = record["vectors_path"]
        if shapefile_path and Path(shapefile_path).suffix.casefold() != ".shp":
            raise ValueError(
                f"Entry {index + 1} in {path} must store a shapefile path in vectors_path."
            )
        points_path = record["points_path"]
        if not validate_points_folder(Path(points_path)):
            log_location_error(
                record["location_id"],
                points_path or "POINTS path not configured",
                "validate POINTS directory",
                f"POINTS directory does not exist or contains no .laz or .las files: {points_path}",
            )


def validate_points_folder(points_directory):
    if not points_directory.is_dir():
        raise FileNotFoundError(f"POINTS directory does not exist: {points_directory}")
    return any(
        file_path.is_file() and file_path.suffix.casefold() in LAZ_SUFFIXES
        for file_path in points_directory.rglob("*")
    )


def point_cloud_paths_by_stem(points_directory):
    paths_by_stem = {}
    for path in points_directory.rglob("*"):
        if not path.is_file() or path.suffix.casefold() not in LAZ_SUFFIXES:
            continue
        paths_by_stem.setdefault(path.stem.casefold(), []).append(path)
    return paths_by_stem


def points_folder_for_shapefile(location, shapefile_path):
    shapefile_parent = Path(shapefile_path).parent
    vector_directory = next(
        (
            ancestor
            for ancestor in (shapefile_parent, *shapefile_parent.parents)
            if ancestor.name.casefold() in VECTOR_DIRECTORY_NAMES
        ),
        None,
    )

    if vector_directory is None:
        log_location_error(
            location.name,
            shapefile_path,
            "find and validate corresponding POINTS folder",
            "No usable POINTS folder found: shapefile path has no VECTORS directory",
        )
        return None

    points_root = vector_directory.parent / "POINTS"
    layer_subdirectories = shapefile_parent.relative_to(vector_directory)
    candidates = (points_root / layer_subdirectories, points_root)
    failures = []

    for candidate in dict.fromkeys(candidates):
        try:
            if validate_points_folder(candidate):
                return candidate
            failures.append(f"{candidate} does not exist or contains no LAS/LAZ files")
        except OSError as error:
            failures.append(f"{candidate}: {error}")

    log_location_error(
        location.name,
        shapefile_path,
        "find and validate corresponding POINTS folder",
        "No usable POINTS folder found; " + "; ".join(failures),
    )
    return None




def read_path():
    global PATH_RECORDS
    if not AUTOMATIC_PATHS_FILE.exists():
        raise FileNotFoundError(f"Automatic paths database {AUTOMATIC_PATHS_FILE} is missing.")
    automatic_records = read_path_records(AUTOMATIC_PATHS_FILE)
    validate_paths(automatic_records, AUTOMATIC_PATHS_FILE)
    PATH_RECORDS = automatic_records


def init_path():
    global PATH_RECORDS
    read_custom_path_records()
    automatic_records = automatic_scan()
    write_path_records(AUTOMATIC_PATHS_FILE, automatic_records)
    if not CUSTOM_PATHS_FILE.exists():
        write_path_records(CUSTOM_PATHS_FILE, [])
    PATH_RECORDS = automatic_records


def find_tile_field_from_columns(columns, shapefile_path):
    fields = [column for column in columns if column.casefold() != "geometry"]
    for preferred in TILE_FIELD_PRIORITIES:
        for field in fields:
            if field.casefold() == preferred:
                return field
    raise ValueError(f"No tile-name field found in {shapefile_path.name}.")


def discover_layers():
    layers = []
    skipped_locations = set()

    for record in PATH_RECORDS:
        location_id = record["location_id"]
        shapefile_path = Path(record["vectors_path"]) if record["vectors_path"] else None
        points_path = Path(record["points_path"]) if record["points_path"] else None
        if shapefile_path is None or points_path is None:
            skipped_locations.add(location_id)
            continue

        tile_field = record["tile_field"]
        layer_name = record["layer_name"]
        layer_id = (
            location_id
            if layer_name.casefold() == location_id.casefold()
            else f"{location_id}/{layer_name}"
        )
        layers.append(
            {
                "location_id": location_id,
                "layer_id": layer_id,
                "layer_name": layer_name,
                "shapefile": shapefile_path,
                "points": points_path,
                "tile_field": tile_field,
            }
        )

    return layers, sorted(skipped_locations, key=str.casefold)


def initialize_layer_registry():
    global LAYERS_BY_ID
    layers, skipped_locations = discover_layers()
    if skipped_locations:
        print("Skipped locations without usable layers: " + ", ".join(skipped_locations))
    layers_by_id = {}
    for layer in layers:
        layer_id = layer["layer_id"]
        if layer_id in layers_by_id:
            raise RuntimeError(f"Layer ID {layer_id!r} is not unique.")
        layer["tile_ids"] = None
        layer["geojson"] = None
        layer["crs"] = None
        layers_by_id[layer_id] = layer
    LAYERS_BY_ID = layers_by_id


def init_boundary():
    global BOUNDARY_DATASETS_BY_ID, LAYERS_BY_ID
    datasets = []
    for layer in LAYERS_BY_ID.values():
        try:
            boundaries = gpd.read_file(layer["shapefile"])
            tile_field = layer["tile_field"] or find_tile_field_from_columns(
                boundaries.columns,
                layer["shapefile"],
            )
            if tile_field not in boundaries.columns:
                raise ValueError(
                    f"Tile field {tile_field!r} is missing from {layer['shapefile']}."
                )
            boundaries[TILE_PROPERTY] = (
                boundaries[tile_field].astype("string").str.strip().fillna("")
            )
            geojson = json.loads(boundaries.to_json(drop_id=True, to_wgs84=True))
        except (OSError, ValueError, RuntimeError) as error:
            log_location_error(
                layer["location_id"],
                layer["shapefile"],
                "read shapefile during boundary initialization",
                error,
            )
            continue

        layer["tile_field"] = tile_field
        layer["tile_ids"] = {
            tile_id
            for tile_id in boundaries[TILE_PROPERTY].astype(str).str.strip()
            if tile_id
        }
        layer["geojson"] = geojson
        layer["crs"] = boundaries.crs.name if boundaries.crs else None
        print(f"Reading {len(boundaries)} boundaries for {layer['layer_id']}.")
        datasets.append(
            {
                "locationId": layer["location_id"],
                "layerId": layer["layer_id"],
                "layerName": layer["layer_name"],
                "tileField": tile_field,
                "crs": layer["crs"],
                "geojson": geojson,
            }
        )

    if not datasets:
        raise RuntimeError("Boundary initialization failed: no usable shapefiles were read.")

    response_payload = json.dumps({"datasets": datasets}).encode("utf-8")
    temporary_path = None
    try:
        DB_DIRECTORY.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=DB_DIRECTORY,
            prefix=".boundaries.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(response_payload)
        os.replace(temporary_path, BOUNDARY_DATA_FILE)
    except OSError as error:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                print(f"Could not remove temporary boundary file {temporary_path}: {cleanup_error}")
        raise RuntimeError(f"Could not write boundary data to {BOUNDARY_DATA_FILE}: {error}") from error

    BOUNDARY_DATASETS_BY_ID = {
        dataset["layerId"]: dataset
        for dataset in datasets
    }
    LAYERS_BY_ID = {
        layer_id: layer
        for layer_id, layer in LAYERS_BY_ID.items()
        if layer_id in BOUNDARY_DATASETS_BY_ID
    }


def read_boundary():
    global BOUNDARY_DATASETS_BY_ID, LAYERS_BY_ID
    try:
        with BOUNDARY_DATA_FILE.open("r", encoding="utf-8") as boundary_file:
            boundary_data = json.load(boundary_file)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Could not read boundary cache {BOUNDARY_DATA_FILE}: {error}. "
            "Use --rebuild to regenerate it."
        ) from error

    datasets = boundary_data.get("datasets") if isinstance(boundary_data, dict) else None
    if not isinstance(datasets, list) or not datasets:
        raise RuntimeError(
            f"Boundary cache has an invalid structure: {BOUNDARY_DATA_FILE}. "
            "Use --rebuild to regenerate it."
        )

    cached_layers = {}
    cached_datasets = {}
    for dataset in datasets:
        if not isinstance(dataset, dict):
            raise RuntimeError(f"Boundary cache contains an invalid dataset: {BOUNDARY_DATA_FILE}.")
        layer_id = dataset.get("layerId")
        layer = LAYERS_BY_ID.get(layer_id)
        geojson = dataset.get("geojson")
        if (
            layer is None
            or not isinstance(geojson, dict)
            or not isinstance(geojson.get("features"), list)
            or not isinstance(dataset.get("tileField"), str)
        ):
            raise RuntimeError(
                f"Boundary cache dataset {layer_id!r} is invalid or does not match configured paths. "
                "Use --rebuild to regenerate it."
            )
        if layer_id in cached_datasets:
            raise RuntimeError(f"Boundary cache contains duplicate layer ID {layer_id!r}.")

        tile_ids = set()
        for feature in geojson["features"]:
            properties = feature.get("properties") if isinstance(feature, dict) else None
            tile_id = properties.get(TILE_PROPERTY) if isinstance(properties, dict) else None
            if isinstance(tile_id, str) and tile_id.strip():
                tile_ids.add(tile_id.strip())
        layer["tile_field"] = dataset["tileField"]
        layer["tile_ids"] = tile_ids
        layer["geojson"] = geojson
        layer["crs"] = dataset.get("crs")
        cached_layers[layer_id] = layer
        cached_datasets[layer_id] = dataset

    LAYERS_BY_ID = cached_layers
    BOUNDARY_DATASETS_BY_ID = cached_datasets


@app.get("/")
def flask_index():
    return send_from_directory(ASSET_ROOT, "index.html")


@app.get("/app.js")
@app.get("/styles.css")
@app.get("/marker.jpg")
def flask_asset():
    return send_from_directory(ASSET_ROOT, request.path.lstrip("/"))


@app.get("/favicon.ico")
def flask_favicon():
    return Response(status=204, headers={"Cache-Control": "no-store"})


@app.get("/api/layers")
def flask_layers():
    response = jsonify(
        layers=[
            {
                "locationId": layer["location_id"],
                "layerId": layer["layer_id"],
                "layerName": layer["layer_name"],
                "tileCount": (
                    len(layer["tile_ids"])
                    if isinstance(layer.get("tile_ids"), set)
                    else None
                ),
            }
            for layer in LAYERS_BY_ID.values()
        ]
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/boundaries")
def flask_boundaries():
    layer_id = request.args.get("layerId")
    if not layer_id:
        return jsonify(error="A layerId query parameter is required."), 400
    dataset = BOUNDARY_DATASETS_BY_ID.get(layer_id)
    if dataset is None:
        return jsonify(error=f"No usable boundary layer found for {layer_id}."), 404
    response = jsonify(dataset)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(413)
def flask_request_too_large(_error):
    return jsonify(error="Invalid or oversized tile selection."), 400


@app.errorhandler(404)
def flask_not_found(_error):
    if request.path.startswith("/api/") and request.method == "POST":
        return jsonify(error="Not found."), 404
    return Response("Not found.", status=404, content_type="text/plain; charset=utf-8")


@app.after_request
def log_tile_selection_response(response):
    if request.path in {"/api/download-plan", "/api/copy-files"}:
        print(
            f"Response: {response.status_code} {request.path} "
            f"{response.get_data(as_text=True)}"
        )
    return response


@app.post("/api/download-plan")
@app.post("/api/copy-files")
def flask_post_tile_selection():
    body = request.get_json()
    selections = body.get("tiles") if isinstance(body, dict) else None
    if not isinstance(selections, list) or not selections:
        return jsonify(error="Select one or more tiles."), 400

    layer_counts_by_location = {}
    for layer in LAYERS_BY_ID.values():
        layer_counts_by_location[layer["location_id"]] = (
            layer_counts_by_location.get(layer["location_id"], 0) + 1
        )
    seen_selections = set()
    point_cloud_paths_by_layer = {}
    files = []
    missing_tiles = []

    for selection in selections:
        location_id = None
        layer_id = None
        tile = None
        layer = None
        try:
            if not isinstance(selection, dict):
                raise ValueError("Tile selections must include a location and tile name.")
            location_id = selection.get("locationId")
            layer_id = selection.get("layerId")
            tile = selection.get("tile")
            if (
                not isinstance(location_id, str)
                or not isinstance(layer_id, str)
                or not layer_id
                or not isinstance(tile, str)
                or not TILE_NAME_PATTERN.fullmatch(tile)
            ):
                raise ValueError("A selection contains an invalid location or tile name.")

            layer = LAYERS_BY_ID.get(layer_id)
            if layer is None:
                raise ValueError(f"No usable 0_75 shapefile found for layer {layer_id}.")
            if location_id != layer["location_id"]:
                raise ValueError(f"Layer {layer_id} does not belong to location {location_id}.")

            selection_key = (layer_id, tile)
            if selection_key in seen_selections:
                continue
            seen_selections.add(selection_key)

            if tile not in layer["tile_ids"]:
                raise ValueError(
                    f"Tile {tile} is not in the {location_id} · {layer['layer_name']} shapefile."
                )
            if layer_id not in point_cloud_paths_by_layer:
                point_cloud_paths_by_layer[layer_id] = point_cloud_paths_by_stem(
                    layer["points"]
                )

            point_cloud_lookup = point_cloud_paths_by_layer[layer_id]
            candidates = [tile]
            if tile.casefold().startswith("q"):
                candidates.append(tile[1:])
            candidate_names = [name.casefold() for name in candidates if name]
            matching_paths = [
                path
                for stem, paths in point_cloud_lookup.items()
                if any(name in stem for name in candidate_names)
                for path in paths
            ]
            if not matching_paths:
                missing_tiles.append(
                    {
                        "locationId": location_id,
                        "layerId": layer_id,
                        "layerName": layer["layer_name"],
                        "tile": tile,
                    }
                )
                continue

            selection_files = []
            for point_cloud_path in matching_paths:
                file_size = point_cloud_path.stat().st_size
                selection_files.append(
                    {
                        "locationId": layer["location_id"],
                        "layerId": layer_id,
                        "layerName": layer["layer_name"],
                        "location": layer["location_id"],
                        "hasSiblingLayers": layer_counts_by_location[layer["location_id"]] > 1,
                        "tile": tile,
                        "name": point_cloud_path.name,
                        "relativePath": str(point_cloud_path.relative_to(layer["points"])),
                        "size": file_size,
                        "source": point_cloud_path,
                    }
                )
            files.extend(selection_files)
        except (KeyError, OSError, TypeError, ValueError, RuntimeError) as error:
            print(
                f"Tile selection failed for location={location_id!r}, "
                f"layer={layer_id!r}, tile={tile!r}: {error}"
            )
            missing_tiles.append(
                {
                    "locationId": location_id,
                    "layerId": layer_id,
                    "layerName": layer["layer_name"] if layer else None,
                    "tile": tile,
                    "error": str(error),
                }
            )

    if request.path == "/api/download-plan":
        response = jsonify(
            {
                "files": [
                    {key: value for key, value in file.items() if key != "source"}
                    for file in files
                ],
                "foundCount": len(files),
                "missingTiles": missing_tiles,
                "totalBytes": sum(file["size"] for file in files),
            }
        )
    else:
        try:
            destination = choose_copy_location()
        except (OSError, tk.TclError) as error:
            return jsonify(error=f"Could not open the copy-location dialog: {error}"), 500
        if destination is None:
            response = jsonify(cancelled=True)
        else:
            destination_path = Path(destination)
            copied_files = []
            skipped_files = []
            copy_errors = []
            for file in files:
                target_directory = destination_path / file["locationId"]
                if file["hasSiblingLayers"]:
                    target_directory /= file["layerName"]
                target_path = target_directory / file["relativePath"]
                copy_label = str(target_path.relative_to(destination_path))
                created = False
                try:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    with file["source"].open("rb") as source:
                        with target_path.open("xb") as target:
                            created = True
                            shutil.copyfileobj(source, target, length=1024 * 1024)
                    copied_files.append(copy_label)
                except FileExistsError as error:
                    if target_path.is_file():
                        skipped_files.append(copy_label)
                    else:
                        copy_errors.append(f"{copy_label}: {error}")
                except OSError as error:
                    if created:
                        try:
                            target_path.unlink()
                        except OSError as cleanup_error:
                            copy_errors.append(
                                f"{copy_label}: partial copy could not be removed: {cleanup_error}"
                            )
                    copy_errors.append(f"{copy_label}: {error}")
            folder_opened = False
            folder_open_error = None
            try:
                os.startfile(str(destination_path))
                folder_opened = True
            except (AttributeError, OSError) as error:
                folder_open_error = str(error)
            response = jsonify(
                {
                    "destination": str(destination_path),
                    "copiedFiles": copied_files,
                    "skippedFiles": skipped_files,
                    "missingTiles": missing_tiles,
                    "errors": copy_errors,
                    "folderOpened": folder_opened,
                    "folderOpenError": folder_open_error,
                }
            )

    response.headers["Cache-Control"] = "no-store"
    return response


def choose_copy_location():
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askdirectory(
            parent=root,
            title="Choose where to copy the selected LAS/LAZ files",
            mustexist=True,
        )
    finally:
        root.destroy()
    return selected or None


if __name__ == "__main__":
    argument_parser = argparse.ArgumentParser()
    argument_parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Regenerate automatic path discovery from the lidar data root.",
    )
    arguments = argument_parser.parse_args()
    LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
    with ERROR_LOG_FILE.open("w", encoding="utf-8"):
        pass
    if arguments.rebuild:
        DB_DIRECTORY.mkdir(parents=True, exist_ok=True)
        init_path()
    else:
        if not AUTOMATIC_PATHS_FILE.exists():
            raise FileNotFoundError("automatic_paths.json is missing in db; run with --rebuild to generate it.")
        read_path()

    initialize_layer_registry()
    if arguments.rebuild:
        init_boundary()
    else:
        read_boundary()

    port = int(os.environ.get("PORT", "8000"))
    print(f"Serving map at http://127.0.0.1:{port}")
    print(f"Automatic paths database: {AUTOMATIC_PATHS_FILE}")
    print(f"Custom paths database: {CUSTOM_PATHS_FILE}")
    print(f"Loaded {len(LAYERS_BY_ID)} boundary layers from the startup cache.")
    serve(app, host="127.0.0.1", port=port)
