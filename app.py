import argparse
import json
import os
import re
import shutil
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog
from urllib.parse import urlparse

import geopandas as gpd


ROOT = Path(__file__).resolve().parent
DATA_ROOT = Path(r"\\lidar\lds\OREGON LIDAR CONSORTIUM PROJECT DATA")
DB_DIRECTORY = ROOT / "db"
AUTOMATIC_PATHS_FILE = DB_DIRECTORY / "automatic_paths.json"
CUSTOM_PATHS_FILE = DB_DIRECTORY / "custom_paths.json"
BOUNDARY_DATA_FILE = DB_DIRECTORY / "boundaries.json"
LOG_DIRECTORY = ROOT / "logs"
LOCATION_ERROR_LOG = None
LOCATION_SHAPEFILES_LOG = None
LOCATION_ERROR_LOG_LOCK = threading.Lock()
PATH_RECORDS = []
BOUNDARY_RESPONSE_PAYLOAD = None
TILE_PROPERTY = "__viewer_tile_id"
TILE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
AUXILIARY_NAME_PATTERN = re.compile(r"photo|ortho", re.IGNORECASE)
VECTOR_DIRECTORY_NAMES = {"vector", "vectors"}
SKIPPED_DIRECTORY_NAMES = {"points", "rasters"}


def append_location_log(log_path, record):
    if log_path is None:
        print("Location logging is not initialized; a log record was not written.")
        return
    try:
        with LOCATION_ERROR_LOG_LOCK:
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as log_error:
        print(f"Could not write location log {log_path}: {log_error}")


def log_location_error(location_name, source_path, operation, error):
    append_location_log(
        LOCATION_ERROR_LOG,
        {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "location": location_name,
            "path": str(source_path),
            "operation": operation,
            "error": str(error),
        }
    )
    print(f"Location read error [{location_name}] during {operation}: {error} (path: {source_path})")


def log_location_shapefiles(location_name, shapefiles):
    append_location_log(
        LOCATION_SHAPEFILES_LOG,
        {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "location": location_name,
            "operation": "discover filtered 0_75 shapefiles",
            "shapefile_count": len(shapefiles),
            "shapefiles": [str(path) for path in sorted(shapefiles)],
        }
    )


def initialize_run_logs():
    global LOCATION_ERROR_LOG, LOCATION_SHAPEFILES_LOG
    LOG_DIRECTORY.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    prefix = f"{timestamp}_{os.getpid()}"
    LOCATION_ERROR_LOG = LOG_DIRECTORY / f"location_errors_{prefix}.jsonl"
    LOCATION_SHAPEFILES_LOG = LOG_DIRECTORY / f"location_shapefiles_{prefix}.jsonl"
    LOCATION_ERROR_LOG.touch(exist_ok=False)
    LOCATION_SHAPEFILES_LOG.touch(exist_ok=False)
    return LOCATION_ERROR_LOG, LOCATION_SHAPEFILES_LOG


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


def automatic_path_records():
    records = []
    try:
        locations = sorted(
            (path for path in DATA_ROOT.iterdir() if path.is_dir()),
            key=lambda path: path.name.casefold(),
        )
    except OSError as error:
        log_location_error("PROJECT_DATA_ROOT", DATA_ROOT, "scan project data folder", error)
        raise RuntimeError(f"Could not discover automatic paths under {DATA_ROOT}: {error}") from error

    for location in locations:
        try:
            _, shapefiles = find_location_vectors(location)
        except OSError as error:
            log_location_error(location.name, location, "inspect vector folders", error)
            raise RuntimeError(f"Could not discover automatic paths for {location}: {error}") from error

        log_location_shapefiles(location.name, shapefiles)
        if not shapefiles:
            records.append(
                {
                    "location_id": location.name,
                    "layer_name": location.name,
                    "vectors_path": "",
                    "points_path": "",
                    "tile_field": "",
                }
            )
            continue

        layer_names = derive_layer_names(location, shapefiles)
        for shapefile_path in shapefiles:
            try:
                points_path = points_folder_for_shapefile(location, shapefile_path)
            except (OSError, ValueError, RuntimeError) as error:
                log_location_error(
                    location.name,
                    shapefile_path,
                    "find corresponding POINTS folder",
                    error,
                )
                continue
            try:
                tile_field = find_tile_field(shapefile_path)
            except (OSError, ValueError, RuntimeError) as error:
                log_location_error(
                    location.name,
                    shapefile_path,
                    "read shapefile tile field",
                    error,
                )
                tile_field = ""
            records.append(
                {
                    "location_id": location.name,
                    "layer_name": layer_names[shapefile_path],
                    "vectors_path": str(shapefile_path),
                    "points_path": str(points_path),
                    "tile_field": tile_field,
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


def write_path_records(path, records):
    with path.open("x", encoding="utf-8") as path_file:
        json.dump(records, path_file, ensure_ascii=False, indent=2)
        path_file.write("\n")


def merge_path_records(automatic_records, custom_records):
    merged = {}
    for record in automatic_records:
        key = (record["location_id"].casefold(), record["layer_name"].casefold())
        if key in merged:
            raise ValueError(
                "Duplicate path database key for location/layer. "
                "Layer names must be unique within each location."
            )
        merged[key] = record

    for record in custom_records:
        key = (record["location_id"].casefold(), record["layer_name"].casefold())
        merged[key] = record
    return list(merged.values())


def validate_shapefile_paths(records, path):
    for index, record in enumerate(records):
        shapefile_path = record["vectors_path"]
        if shapefile_path and Path(shapefile_path).suffix.casefold() != ".shp":
            raise ValueError(
                f"Entry {index + 1} in {path} must store a shapefile path in vectors_path."
            )


def initialize_path_database():
    global PATH_RECORDS
    DB_DIRECTORY.mkdir(parents=True, exist_ok=True)

    if not AUTOMATIC_PATHS_FILE.exists():
        try:
            write_path_records(AUTOMATIC_PATHS_FILE, automatic_path_records())
        except FileExistsError:
            pass

    automatic_records = read_path_records(AUTOMATIC_PATHS_FILE)

    if not CUSTOM_PATHS_FILE.exists():
        try:
            write_path_records(CUSTOM_PATHS_FILE, [])
        except FileExistsError:
            pass

    custom_records = read_path_records(CUSTOM_PATHS_FILE)

    validate_shapefile_paths(automatic_records, AUTOMATIC_PATHS_FILE)
    validate_shapefile_paths(custom_records, CUSTOM_PATHS_FILE)
    PATH_RECORDS = merge_path_records(automatic_records, custom_records)
    return PATH_RECORDS


def points_folder_for_shapefile(location, shapefile_path):
    relative_parts = shapefile_path.relative_to(location).parts
    vector_indexes = [
        index
        for index, part in enumerate(relative_parts[:-1])
        if part.casefold() in VECTOR_DIRECTORY_NAMES
    ]
    if not vector_indexes:
        raise ValueError(f"No VECTOR/VECTORS parent found for {shapefile_path}.")
    vector_index = vector_indexes[-1]
    return location.joinpath(*relative_parts[:vector_index], "POINTS", *relative_parts[vector_index + 1 : -1])


def find_tile_field(shapefile_path):
    columns = list(gpd.read_file(shapefile_path, rows=0).columns)
    fields = [column for column in columns if column.casefold() != "geometry"]
    priorities = ("tile", "las_id","tile_id","name_0_75", "name_0_375", "text", "qquadtile", "tilekey", "tile_num")
    for preferred in priorities:
        for field in fields:
            if field.casefold() == preferred:
                return field
    raise ValueError(f"No tile-name field found in {shapefile_path.name}.")


def discover_layers():
    layers = []
    skipped_locations = set()
    found_shapefiles = {}

    for record in PATH_RECORDS:
        location_id = record["location_id"]
        shapefile_path = Path(record["vectors_path"]) if record["vectors_path"] else None
        points_path = Path(record["points_path"]) if record["points_path"] else None
        if shapefile_path is None or points_path is None:
            skipped_locations.add(location_id)
            found_shapefiles.setdefault(location_id, set())
            continue

        found_shapefiles.setdefault(location_id, set()).add(shapefile_path)
        tile_field = record["tile_field"]
        if not tile_field:
            skipped_locations.add(location_id)
            continue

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
                "name": location_id,
                "shapefile": shapefile_path,
                "points": points_path,
                "tile_field": tile_field,
            }
        )

    for location_id, shapefiles in found_shapefiles.items():
        log_location_shapefiles(location_id, sorted(shapefiles, key=lambda path: str(path).casefold()))
    return layers, sorted(skipped_locations, key=str.casefold)


def initialize_boundary_data(force=False):
    global BOUNDARY_RESPONSE_PAYLOAD
    BOUNDARY_RESPONSE_PAYLOAD = None
    if BOUNDARY_DATA_FILE.exists() and not force:
        try:
            response_payload = BOUNDARY_DATA_FILE.read_bytes()
            cached_data = json.loads(response_payload)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError(
                f"Could not load existing boundary data {BOUNDARY_DATA_FILE}: {error}. "
                "Use --rebuild-boundaries to regenerate it."
            ) from error
        if (
            not isinstance(cached_data, dict)
            or not isinstance(cached_data.get("datasets"), list)
            or not cached_data["datasets"]
            or not isinstance(cached_data.get("skippedLocations"), list)
        ):
            raise RuntimeError(
                f"Existing boundary data has an invalid structure: {BOUNDARY_DATA_FILE}. "
                "Use --rebuild-boundaries to regenerate it."
            )
        BOUNDARY_RESPONSE_PAYLOAD = response_payload
        print(
            f"Boundary initialization: loaded existing data from {BOUNDARY_DATA_FILE} "
            f"({len(response_payload)} bytes). Use --rebuild-boundaries to regenerate."
        )
        return

    layers, skipped_locations = discover_layers()
    print(
        "Boundary initialization: discovered "
        f"{len(layers)} usable layers and {len(skipped_locations)} skipped locations."
    )
    datasets = []
    read_failed = False

    for index, layer_info in enumerate(layers, start=1):
        layer_started_at = time.perf_counter()
        try:
            boundaries = gpd.read_file(layer_info["shapefile"])
            if layer_info["tile_field"] not in boundaries.columns:
                raise ValueError(
                    f"Tile field {layer_info['tile_field']!r} is missing from "
                    f"{layer_info['shapefile']}."
                )
            boundaries[TILE_PROPERTY] = (
                boundaries[layer_info["tile_field"]].astype("string").str.strip().fillna("")
            )
            geojson = json.loads(boundaries.to_json(drop_id=True, to_wgs84=True))
        except (OSError, ValueError, RuntimeError) as error:
            read_failed = True
            log_location_error(
                layer_info["name"],
                layer_info["shapefile"],
                "read shapefile during boundary initialization",
                error,
            )
            continue

        print(
            f"Boundary initialization: prepared {len(boundaries)} features for "
            f"{layer_info['location_id']} / {layer_info['layer_name']} "
            f"({index}/{len(layers)}) in {time.perf_counter() - layer_started_at:.2f}s."
        )
        datasets.append(
            {
                "locationId": layer_info["location_id"],
                "layerId": layer_info["layer_id"],
                "layerName": layer_info["layer_name"],
                "name": layer_info["name"],
                "tileField": layer_info["tile_field"],
                "crs": boundaries.crs.name if boundaries.crs else None,
                "geojson": geojson,
            }
        )

    if not datasets:
        print("Boundary initialization failed: no usable 0_75 shapefiles were read.")
        return
    if read_failed:
        print("Boundary initialization is incomplete because one or more shapefile reads failed.")

    response_payload = json.dumps(
        {
            "datasets": datasets,
            "skippedLocations": skipped_locations,
        }
    ).encode("utf-8")
    DB_DIRECTORY.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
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
    except OSError:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as cleanup_error:
                print(f"Could not remove temporary boundary file {temporary_path}: {cleanup_error}")
        raise

    BOUNDARY_RESPONSE_PAYLOAD = response_payload
    print(
        f"Boundary initialization complete: saved {len(response_payload)} bytes "
        f"to {BOUNDARY_DATA_FILE}."
    )


class MapRequestHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        endpoint = urlparse(self.path).path
        print(f"Received GET {self.path} from {self.client_address[0]}.")
        if endpoint.startswith("/api/"):
            self.api_request_started_at = time.perf_counter()
            print(f"Received GET {self.path} from {self.client_address[0]}.")
        if endpoint == "/favicon.ico":
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if endpoint != "/api/boundaries":
            return super().do_GET()

        if BOUNDARY_RESPONSE_PAYLOAD is None:
            print("Boundary API: no boundary data is available from initialization.")
            self.send_json(500, {"error": "No usable 0_75 shapefiles were found."})
            return
        print(
            f"Boundary API: serving initialized boundary data "
            f"({len(BOUNDARY_RESPONSE_PAYLOAD)} bytes; no shapefile reads)."
        )
        self.send_json_bytes(200, BOUNDARY_RESPONSE_PAYLOAD)

    def do_POST(self):
        endpoint = urlparse(self.path).path
        if endpoint.startswith("/api/"):
            self.api_request_started_at = time.perf_counter()
            print(f"Received POST {self.path} from {self.client_address[0]}.")
        if endpoint not in {"/api/download-plan", "/api/copy-files"}:
            self.send_json(404, {"error": "Not found."})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid request length."})
            return
        if content_length <= 0 or content_length > 2_000_000:
            self.send_json(400, {"error": "Invalid or oversized tile selection."})
            return

        try:
            body = json.loads(self.rfile.read(content_length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.send_json(400, {"error": "Request body must be valid JSON."})
            return

        selections = body.get("tiles") if isinstance(body, dict) else None
        if not isinstance(selections, list) or not selections:
            self.send_json(400, {"error": "Select one or more tiles."})
            return

        unique_selections = []
        selection_keys = set()
        for selection in selections:
            if not isinstance(selection, dict):
                self.send_json(400, {"error": "Tile selections must include a location and tile name."})
                return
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
                self.send_json(400, {"error": "A selection contains an invalid location or tile name."})
                return
            key = (location_id, layer_id, tile)
            if key not in selection_keys:
                selection_keys.add(key)
                unique_selections.append(key)

        layers, _ = discover_layers()
        layers_by_id = {
            (layer["location_id"], layer["layer_id"]): layer
            for layer in layers
        }
        layer_counts_by_location = {}
        for layer in layers:
            layer_counts_by_location[layer["location_id"]] = (
                layer_counts_by_location.get(layer["location_id"], 0) + 1
            )
        known_tiles_by_layer = {}
        files = []
        missing_tiles = []
        laz_paths_by_layer = {}

        for location_id, layer_id, tile in unique_selections:
            layer_key = (location_id, layer_id)
            layer = layers_by_id.get(layer_key)
            if layer is None:
                self.send_json(
                    400,
                    {"error": f"No usable 0_75 shapefile found for {location_id} · {layer_id}."},
                )
                return

            if layer_key not in known_tiles_by_layer:
                try:
                    tile_column = gpd.read_file(
                        layer["shapefile"],
                        columns=[layer["tile_field"]],
                    )[layer["tile_field"]]
                    known_tiles_by_layer[layer_key] = set(
                        tile_column.dropna().astype(str).str.strip()
                    )
                except (OSError, ValueError, RuntimeError) as error:
                    log_location_error(
                        location_id,
                        layer["shapefile"],
                        "read tile identifiers",
                        error,
                    )
                    self.send_json(500, {"error": "Could not validate the selected tiles."})
                    return

            if tile not in known_tiles_by_layer[layer_key]:
                self.send_json(
                    400,
                    {"error": f"Tile {tile} is not in the {location_id} · {layer['layer_name']} shapefile."},
                )
                return

            if layer_key not in laz_paths_by_layer:
                try:
                    laz_paths_by_layer[layer_key] = {
                        path.stem.casefold(): path for path in layer["points"].glob("*.laz")
                    }
                except OSError as error:
                    self.send_json(500, {"error": f"Could not inspect {layer['points']}: {error}"})
                    return

            laz_lookup = laz_paths_by_layer[layer_key]
            candidates = [tile]
            if tile.casefold().startswith("q"):
                candidates.append(tile[1:])
            laz_path = next(
                (laz_lookup[name.casefold()] for name in candidates if name.casefold() in laz_lookup),
                None,
            )
            if laz_path is None:
                missing_tiles.append(
                    {
                        "locationId": location_id,
                        "layerId": layer_id,
                        "layerName": layer["layer_name"],
                        "tile": tile,
                    }
                )
                continue

            try:
                file_size = laz_path.stat().st_size
            except OSError as error:
                self.send_json(500, {"error": f"Could not inspect {laz_path}: {error}"})
                return
            files.append(
                {
                    "locationId": location_id,
                    "layerId": layer_id,
                    "layerName": layer["layer_name"],
                    "location": layer["name"],
                    "hasSiblingLayers": layer_counts_by_location[location_id] > 1,
                    "tile": tile,
                    "name": laz_path.name,
                    "size": file_size,
                    "source": laz_path,
                }
            )

        if endpoint == "/api/download-plan":
            self.send_json(
                200,
                {
                    "files": [
                        {key: value for key, value in file.items() if key != "source"}
                        for file in files
                    ],
                    "foundCount": len(files),
                    "missingTiles": missing_tiles,
                    "totalBytes": sum(file["size"] for file in files),
                },
            )
            return

        try:
            destination = self.choose_copy_location()
        except (OSError, tk.TclError) as error:
            self.send_json(500, {"error": f"Could not open the copy-location dialog: {error}"})
            return
        if destination is None:
            self.send_json(200, {"cancelled": True})
            return

        destination_path = Path(destination)
        copied_files = []
        skipped_files = []
        copy_errors = []
        for file in files:
            target_directory = destination_path / file["locationId"]
            if file["hasSiblingLayers"]:
                target_directory /= file["layerName"]
            target_path = target_directory / file["name"]
            relative_target = target_path.relative_to(destination_path)
            copy_label = str(relative_target)
            created = False
            try:
                target_directory.mkdir(parents=True, exist_ok=True)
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

        self.send_json(
            200,
            {
                "destination": str(destination_path),
                "copiedFiles": copied_files,
                "skippedFiles": skipped_files,
                "missingTiles": missing_tiles,
                "errors": copy_errors,
                "folderOpened": folder_opened,
                "folderOpenError": folder_open_error,
            },
        )

    def choose_copy_location(self):
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            selected = filedialog.askdirectory(
                parent=root,
                title="Choose where to copy the selected LAZ files",
                mustexist=True,
            )
        finally:
            root.destroy()
        return selected or None

    def send_json(self, status, data):
        response = json.dumps(data).encode("utf-8")
        self.send_json_bytes(status, response)

    def send_json_bytes(self, status, response):
        endpoint = urlparse(self.path).path
        if endpoint.startswith("/api/"):
            elapsed = time.perf_counter() - getattr(
                self, "api_request_started_at", time.perf_counter()
            )
            print(
                f"Sending {status} response for {endpoint} to {self.client_address[0]} "
                f"({len(response)} bytes, {elapsed:.2f}s)."
            )
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(response)


if __name__ == "__main__":
    argument_parser = argparse.ArgumentParser()
    argument_parser.add_argument(
        "--rebuild-boundaries",
        action="store_true",
        help="Regenerate boundaries.json from the discovered shapefiles.",
    )
    arguments = argument_parser.parse_args()
    error_log, shapefile_log = initialize_run_logs()
    initialize_path_database()
    initialize_boundary_data(force=arguments.rebuild_boundaries)
    port = int(os.environ.get("PORT", "8000"))
    print(f"Serving map at http://127.0.0.1:{port}")
    print(f"Searching for 0_75 shapefiles under {DATA_ROOT}")
    print(f"Automatic paths database: {AUTOMATIC_PATHS_FILE}")
    print(f"Custom paths database: {CUSTOM_PATHS_FILE}")
    print(f"Initialized boundary data: {BOUNDARY_DATA_FILE}")
    print(f"Location errors log: {error_log}")
    print(f"Location shapefiles log: {shapefile_log}")
    ThreadingHTTPServer(("127.0.0.1", port), MapRequestHandler).serve_forever()
