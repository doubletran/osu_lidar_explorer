window.addEventListener("error", (event) => {
  console.error("Unhandled map page error:", {
    message: event.message,
    file: event.filename,
    line: event.lineno,
    column: event.colno,
    error: event.error,
  });
});
window.addEventListener("unhandledrejection", (event) => {
  console.error("Unhandled map page promise rejection:", event.reason);
});
console.info("Map viewer script loaded.", {
  page: window.location.href,
  readyState: document.readyState,
  leafletLoaded: typeof L !== "undefined",
});

const layerList = document.getElementById("layer-list");
const layerCount = document.getElementById("layer-count");
const layerSearch = document.getElementById("layer-search");
const fitButton = document.getElementById("fit-button");
const selectAllLayersToggle = document.getElementById("select-all-layers");
const layerLoading = document.getElementById("layer-loading");
const layerLoadingMessage = layerLoading.querySelector("span:last-child");
const drawBoxButton = document.getElementById("draw-box-button");
const selectionLabel = document.getElementById("selection-label");
const selectionHint = document.getElementById("selection-hint");
const selectedList = document.getElementById("selected-list");
const clearSelectionButton = document.getElementById("clear-selection-button");
const reviewLazButton = document.getElementById("review-laz-button");
const lazModal = document.getElementById("laz-modal");

const lazResults = document.getElementById("laz-results");
const lazTotalCount = document.getElementById("laz-total-count");
const lazTotalSize = document.getElementById("laz-total-size");
const closeLazModalButton = document.getElementById("laz-modal-close");
const doneLazModalButton = document.getElementById("laz-modal-done");
const copyLazButton = document.getElementById("copy-laz-button");
const copyLazButtonLabel = document.getElementById("copy-laz-button-label");
const copyLazLoading = document.getElementById("copy-laz-loading");

const map = typeof L === "undefined" ? null : L.map("map", { zoomControl: true }).setView([44.0, -120.7], 6);
const canvasRenderer = map ? L.canvas({ padding: 0.5 }) : null;
console.info("Map initialization result.", {
  leafletLoaded: typeof L !== "undefined",
  mapElementFound: Boolean(document.getElementById("map")),
  mapCreated: Boolean(map),
});

if (map) {
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
} else {
  console.error("Leaflet map unavailable; boundary API request will not be made.");
  setStatus("The map library did not load. Check your internet connection and reload.", true);
}

let loadedLayers = [];
const tileItems = new Map();
const selectedTileIds = new Set();
let boxModeEnabled = false;
let boxDrawing = null;
let boxRectangle = null;
let drawingPointerId = null;
let downloadPlan = null;
let suppressTileClicksUntil = 0;

layerSearch.addEventListener("input", renderLayers);
selectAllLayersToggle.addEventListener("change", () => setAllLayersVisible(selectAllLayersToggle.checked));
fitButton.addEventListener("click", fitAllLayers);
drawBoxButton.addEventListener("click", () => setBoxMode(!boxModeEnabled));
clearSelectionButton.addEventListener("click", clearSelection);
reviewLazButton.addEventListener("click", reviewLazFiles);
closeLazModalButton.addEventListener("click", () => lazModal.close());
doneLazModalButton.addEventListener("click", () => lazModal.close());
copyLazButton.addEventListener("click", copyLazFiles);

if (map) {
  const mapContainer = map.getContainer();
  mapContainer.addEventListener("pointerdown", startBoxDrawing, true);
  window.addEventListener("pointermove", updateBoxDrawing);
  window.addEventListener("pointerup", finishBoxDrawing);
  window.addEventListener("pointercancel", cancelBoxDrawing);
}

console.info("Starting initial boundary load.");
loadConfiguredShapefile();

function yieldToBrowser() {
  return new Promise((resolve) => window.setTimeout(resolve, 0));
}

async function loadConfiguredShapefile() {
  if (!map) {
    console.error("Boundary load skipped because the map was not initialized.");
    return;
  }
  const loadStartedAt = performance.now();
  clearLayers();
  layerLoading.hidden = false;
  layerLoadingMessage.textContent = "Loading boundary layer list...";

  try {
    await new Promise((resolve) => requestAnimationFrame(resolve));
    const response = await fetch("/api/layers", { cache: "no-store" });
    const result = await response.json();
    if (!response.ok) {
      throw new Error(result.error || `The server returned HTTP ${response.status}.`);
    }
    if (!Array.isArray(result.layers)) {
      throw new Error("The server returned an invalid boundary layer list.");
    }

    loadedLayers = result.layers.map((dataset) => {
      if (
        typeof dataset.locationId !== "string" ||
        typeof dataset.layerId !== "string" ||
        typeof dataset.layerName !== "string"
      ) {
        throw new Error("The server returned invalid boundary layer metadata.");
      }
      const tileCount = Number.isInteger(dataset.tileCount) && dataset.tileCount >= 0
        ? dataset.tileCount
        : null;
      return {
        locationId: dataset.locationId,
        layerId: dataset.layerId,
        layerName: dataset.layerName,
        tileCount,
        color: colorForName(dataset.layerId),
        layer: L.featureGroup(),
        loaded: false,
        loading: false,
        loadPromise: null,
        visible: false,
      };
    });
    renderLayers();
    renderSelectionSummary();
    console.info(`Registered ${loadedLayers.length} boundary layers in ${Math.round(performance.now() - loadStartedAt)}ms.`);
  } catch (error) {
    clearLayers();
    setStatus(error.message || "Could not load boundary layer information.", true);
    console.error("Boundary shapefile loading failed.", {
      elapsedMs: Math.round(performance.now() - loadStartedAt),
      error,
    });
  } finally {
    layerLoading.hidden = true;
  }
}

async function loadLayerBoundaries(item) {
  if (item.loaded) return;
  if (item.loadPromise) return item.loadPromise;

  item.loading = true;
  renderLayers();
  item.loadPromise = (async () => {
    try {
      const requestUrl = `/api/boundaries?layerId=${encodeURIComponent(item.layerId)}`;
      const response = await fetch(requestUrl, { cache: "no-store" });
      const dataset = await response.json();
      if (!response.ok) {
        throw new Error(dataset.error || `The server returned HTTP ${response.status}.`);
      }
      if (
        dataset.layerId !== item.layerId ||
        !dataset.geojson ||
        dataset.geojson.type !== "FeatureCollection" ||
        !Array.isArray(dataset.geojson.features)
      ) {
        throw new Error(`The server returned invalid GeoJSON for ${item.layerName}.`);
      }
      const features = dataset.geojson.features;
      if (features.length === 0) {
        throw new Error(`${item.layerName} contains no features.`);
      }
      const geoJsonOptions = {
        renderer: canvasRenderer,
        style: {
          color: item.color,
          weight: 1.5,
          opacity: 0.9,
          fillColor: item.color,
          fillOpacity: 0.07,
        },
        onEachFeature: (feature, featureLayer) => {
          const properties = feature.properties || {};
          const tileId = String(properties.__viewer_tile_id || "");
          if (!tileId) return;
          const selectionId = JSON.stringify([item.locationId, item.layerId, tileId]);
          let tileItem = tileItems.get(selectionId);
          if (!tileItem) {
            tileItem = {
              layers: [],
              label: `${item.layerId} · ${tileId}`,
              locationId: item.locationId,
              layerId: item.layerId,
              layerName: item.layerName,
              tileId,
              color: item.color,
            };
            tileItems.set(selectionId, tileItem);
          }
          tileItem.layers.push(featureLayer);
          featureLayer.on("click", (event) => {
            L.DomEvent.stop(event.originalEvent);
            if (Date.now() < suppressTileClicksUntil) return;
            toggleTile(selectionId);
          });
        },
      };

      for (let offset = 0; offset < features.length; offset += 100) {
        const featureBatch = features.slice(offset, offset + 100);
        item.layer.addLayer(
          L.geoJSON({ type: "FeatureCollection", features: featureBatch }, geoJsonOptions),
        );
        await yieldToBrowser();
      }
      item.loaded = true;
    } catch (error) {
      item.layer.clearLayers();
      for (const [selectionId, tileItem] of tileItems) {
        if (tileItem.layerId === item.layerId) {
          tileItems.delete(selectionId);
          selectedTileIds.delete(selectionId);
        }
      }
      throw error;
    }
  })().finally(() => {
    item.loading = false;
    item.loadPromise = null;
    renderLayers();
    renderSelectionSummary();
  });
  return item.loadPromise;
}

function renderLayers() {
  layerList.replaceChildren();
  const visibleCount = loadedLayers.filter((item) => item.visible).length;
  const query = layerSearch.value.trim().toLocaleLowerCase();
  layerCount.textContent = `${visibleCount} visible · ${loadedLayers.length} total`;
  fitButton.disabled = visibleCount === 0;
  drawBoxButton.disabled = visibleCount === 0;
  selectAllLayersToggle.disabled = loadedLayers.length === 0;
  selectAllLayersToggle.checked = loadedLayers.length > 0 && visibleCount === loadedLayers.length;
  selectAllLayersToggle.indeterminate = visibleCount > 0 && visibleCount < loadedLayers.length;
  if (boxModeEnabled && visibleCount === 0) setBoxMode(false);

  const groupedLayers = new Map();
  for (const item of loadedLayers) {
    if (!groupedLayers.has(item.locationId)) groupedLayers.set(item.locationId, []);
    groupedLayers.get(item.locationId).push(item);
  }

  let renderedGroups = 0;
  for (const [locationId, items] of groupedLayers) {
    const locationMatches = locationId.toLocaleLowerCase().includes(query);
    const matchingItems = query && !locationMatches
      ? items.filter((item) => item.layerName.toLocaleLowerCase().includes(query))
      : items;
    if (matchingItems.length === 0) continue;

    renderedGroups += 1;
    if (items.length === 1) {
      const item = items[0];
      const row = document.createElement("li");
      row.className = "layer-item";
      row.append(
        createLayerRow(
          item,
          locationId,
          layerMetadataText(item),
          () => setLayerVisibility(item, !item.visible),
          () => fitLayer(item.layer),
          item.visible,
          !item.visible,
        ),
      );
      layerList.append(row);
      continue;
    }

    const group = document.createElement("li");
    group.className = "layer-group";
    const groupVisibleCount = items.filter((item) => item.visible).length;
    group.append(
      createLayerRow(
        items[0],
        locationId,
        `${groupVisibleCount}/${items.length} sublayers visible`,
        (visible) => setGroupVisibility(items, visible),
        () => fitLayers(items),
        groupVisibleCount === items.length,
        groupVisibleCount > 0 && groupVisibleCount < items.length,
        "layer-parent",
      ),
    );

    const children = document.createElement("ul");
    children.className = "layer-children";
    for (const item of matchingItems) {
      const child = document.createElement("li");
      child.className = "layer-item layer-child";
      child.append(
        createLayerRow(
          item,
          item.layerName,
          layerMetadataText(item),
          () => setLayerVisibility(item, !item.visible),
          () => fitLayer(item.layer),
          item.visible,
          !item.visible,
          "layer-sublayer",
        ),
      );
      children.append(child);
    }
    group.append(children);
    layerList.append(group);
  }

  if (renderedGroups === 0) {
    const empty = document.createElement("li");
    empty.className = "empty-layers";
    empty.textContent = query ? "No matching boundary layers." : "No boundary layers configured.";
    layerList.append(empty);
  }
}

function layerMetadataText(item) {
  if (item.loading) return "Loading boundaries…";
  if (item.tileCount === null) return "";
  return `${item.tileCount.toLocaleString()} ${item.tileCount === 1 ? "tile" : "tiles"}`;
}

function createLayerRow(item, label, metadataText, onToggle, onFit, checked, indeterminate = false, className = "") {
  const row = document.createElement("div");
  row.className = `layer-row ${className}`.trim();

  const toggle = document.createElement("input");
  toggle.className = "layer-toggle";
  toggle.type = "checkbox";
  toggle.checked = checked;
  toggle.indeterminate = indeterminate;
  toggle.setAttribute("aria-label", `Show ${label}`);
  toggle.addEventListener("change", () => onToggle(toggle.checked));

  const swatch = document.createElement("span");
  swatch.className = "layer-color";
  swatch.style.backgroundColor = item.color;
  swatch.setAttribute("aria-hidden", "true");

  const info = document.createElement("span");
  info.className = "layer-info";

  const name = document.createElement("span");
  name.className = "layer-name";
  name.textContent = label;
  name.title = label;

  const metadata = document.createElement("span");
  metadata.className = "layer-meta";
  metadata.setAttribute("aria-live", "polite");
  if (item.loading) {
    const spinner = document.createElement("span");
    spinner.className = "loading-spinner layer-row-spinner";
    spinner.setAttribute("aria-hidden", "true");
    metadata.append(spinner, document.createTextNode(` ${metadataText}`));
  } else {
    metadata.textContent = metadataText;
  }

  const fit = document.createElement("button");
  fit.className = "fit-layer";
  fit.type = "button";
  fit.textContent = "⌖";
  fit.title = `Zoom to ${label}`;
  fit.setAttribute("aria-label", `Zoom to ${label}`);
  fit.disabled = !item.visible && !indeterminate;
  fit.addEventListener("click", onFit);

  info.append(name, metadata);
  row.append(toggle, swatch, info, fit);
  return row;
}

async function setLayerVisibility(item, visible, fitAfterLoad = true) {
  if (item.visible === visible && (!visible || item.loaded)) return;
  item.visible = visible;
  if (!visible) {
    map.removeLayer(item.layer);
    if (boxModeEnabled && !loadedLayers.some((layer) => layer.visible)) setBoxMode(false);
    renderLayers();
    return;
  }

  renderLayers();
  try {
    await loadLayerBoundaries(item);
    if (!item.visible) return;
    item.layer.addTo(map);
    renderLayers();
    if (fitAfterLoad) fitLayer(item.layer);
  } catch (error) {
    item.visible = false;
    renderLayers();
    setStatus(error.message || `Could not load ${item.layerName}.`, true);
  }
}

async function setGroupVisibility(items, visible) {
  await Promise.all(items.map((item) => setLayerVisibility(item, visible, false)));
  if (visible) fitLayers(items);
}

async function setAllLayersVisible(visible) {
  await Promise.all(
    loadedLayers.map((item) => setLayerVisibility(item, visible, false)),
  );
  if (!visible && boxModeEnabled) setBoxMode(false);
  renderLayers();
  if (visible) fitAllLayers();
}

function fitAllLayers() {
  fitLayers(loadedLayers);
}

function fitLayers(items) {
  if (!map) return;
  const visible = items
    .filter((item) => item.visible && map.hasLayer(item.layer))
    .map((item) => item.layer)
    .filter((layer) => layer.getLayers().length > 0);
  if (visible.length === 0) return;

  const bounds = L.featureGroup(visible).getBounds();
  if (bounds.isValid()) map.fitBounds(bounds, { padding: [28, 28], maxZoom: 15 });
}

function fitLayer(layer) {
  if (!map || !map.hasLayer(layer)) return;
  const bounds = layer.getBounds();
  if (bounds.isValid()) map.fitBounds(bounds, { padding: [28, 28], maxZoom: 15 });
}

function clearLayers() {
  setBoxMode(false);
  for (const item of loadedLayers) map.removeLayer(item.layer);
  loadedLayers = [];
  tileItems.clear();
  selectedTileIds.clear();
  invalidateDownloadReview();
  renderLayers();
  renderSelectionSummary();
}

function toggleTile(tileId) {
  if (selectedTileIds.has(tileId)) selectedTileIds.delete(tileId);
  else selectedTileIds.add(tileId);
  updateTileStyle(tileId);
  invalidateDownloadReview();
  renderSelectionSummary();
  setStatus(
    `${selectedTileIds.size.toLocaleString()} ${
      selectedTileIds.size === 1 ? "tile" : "tiles"
    } selected. Confirm to find matching LAZ files.`,
  );
}

function selectedTilePairs() {
  return Array.from(selectedTileIds, (selectionId) => {
    const item = tileItems.get(selectionId);
    return {
      locationId: item.locationId,
      layerId: item.layerId,
      tile: item.tileId,
    };
  });
}

function selectTilesInBounds(bounds) {
  let added = 0;
  for (const [tileId, item] of tileItems) {
    if (
      item.layers.some((layer) => map.hasLayer(layer) && bounds.intersects(layer.getBounds())) &&
      !selectedTileIds.has(tileId)
    ) {
      selectedTileIds.add(tileId);
      updateTileStyle(tileId);
      added += 1;
    }
  }
  if (added > 0) invalidateDownloadReview();
  renderSelectionSummary();
  selectionHint.textContent = `${added.toLocaleString()} intersecting ${
    added === 1 ? "tile" : "tiles"
  } added. Click selected tiles to remove them.`;
  setStatus(
    `Added ${added.toLocaleString()} tiles · ${selectedTileIds.size.toLocaleString()} unique tiles selected.`,
  );
}

function updateTileStyle(tileId) {
  const item = tileItems.get(tileId);
  if (!item) return;
  if (selectedTileIds.has(tileId)) {
    item.layers.forEach((layer) =>
      layer.setStyle({
        color: "#8a5700",
        weight: 2.5,
        fillColor: "#f2b84b",
        fillOpacity: 0.55,
      }),
    );
  } else {
    item.layers.forEach((layer) =>
      layer.setStyle({
        color: item.color,
        weight: 1.5,
        fillColor: item.color,
        fillOpacity: 0.07,
      }),
    );
  }
}

function renderSelectionSummary() {
  const count = selectedTileIds.size;
  selectionLabel.textContent = `${count.toLocaleString()} ${count === 1 ? "tile" : "tiles"} selected`;
  clearSelectionButton.disabled = count === 0;
  reviewLazButton.disabled = count === 0;
  selectedList.replaceChildren();

  const selected = Array.from(selectedTileIds, (tileId) => tileItems.get(tileId)).filter(Boolean);
  const visibleItems = selected.slice(0, 8);
  for (const item of visibleItems) {
    const row = document.createElement("li");
    row.textContent = item.label;
    selectedList.append(row);
  }
  if (selected.length > visibleItems.length) {
    const remaining = document.createElement("li");
    remaining.className = "remaining-tiles";
    remaining.textContent = `and ${(selected.length - visibleItems.length).toLocaleString()} more`;
    selectedList.append(remaining);
  }
}

function clearSelection() {
  const clearedTileIds = Array.from(selectedTileIds);
  selectedTileIds.clear();
  for (const tileId of clearedTileIds) updateTileStyle(tileId);
  invalidateDownloadReview();
  renderSelectionSummary();
  selectionHint.textContent = "Click tiles to select them, or draw a box on the map.";
  setStatus("Tile selection cleared.");
}

function invalidateDownloadReview() {
  downloadPlan = null;
  if (lazModal.open) lazModal.close();

  lazResults.replaceChildren();
  lazTotalCount.textContent = "0";
  lazTotalSize.textContent = "0 B";
  copyLazButton.disabled = true;
}

async function reviewLazFiles() {
  if (selectedTileIds.size === 0) return;
  const requestedTiles = Array.from(selectedTileIds);
  invalidateDownloadReview();
  reviewLazButton.disabled = true;
  reviewLazButton.textContent = "Finding matching LAZ files…";
  setStatus("Searching the POINTS folder for the selected tiles…");

  try {
    const response = await fetch("/api/download-plan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tiles: selectedTilePairs() }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `The server returned HTTP ${response.status}.`);
    if (
      requestedTiles.length !== selectedTileIds.size ||
      requestedTiles.some((tileId) => !selectedTileIds.has(tileId))
    ) {
      return;
    }

    downloadPlan = result;
    lazResults.replaceChildren();
    const rows = [
      ...result.files.map((file) => ({ ...file, available: true })),
      ...result.missingTiles.map((item) => ({
        ...item,
        location: item.locationId,
        name: "Missing",
        size: null,
        available: false,
      })),
    ];
    for (const file of rows) {
      const row = document.createElement("tr");
      const values = [
        file.layerId,
        file.relativePath || file.name,
        file.available ? formatBytes(file.size) : "—",
      ];
      for (const [index, value] of values.entries()) {
        const cell = document.createElement("td");
        cell.textContent = value;
        if (index === 1) {
          cell.className = file.available ? "laz-availability-found" : "laz-availability-missing";
        }
        row.append(cell);
      }
      lazResults.append(row);
    }
    lazTotalCount.textContent = result.foundCount.toLocaleString();
    lazTotalSize.textContent = formatBytes(result.totalBytes);
    copyLazButton.disabled = result.files.length === 0;
    lazModal.showModal();
    setStatus("LAZ file review is ready. Confirm to choose a copy destination.", false, true);
  } catch (error) {
    setStatus(error.message || "Could not find the matching LAZ files.", true);
  } finally {
    reviewLazButton.textContent = "Find LAZ files";
    reviewLazButton.disabled = selectedTileIds.size === 0;
  }
}

async function copyLazFiles() {
  if (!downloadPlan || downloadPlan.files.length === 0) return;
  const plan = downloadPlan;
  copyLazButton.disabled = true;
  copyLazButton.setAttribute("aria-busy", "true");
  copyLazButtonLabel.hidden = true;
  copyLazLoading.hidden = false;
  setStatus("Choose a destination folder in the folder dialog…");
  try {
    const response = await fetch("/api/copy-files", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tiles: selectedTilePairs() }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `The server returned HTTP ${response.status}.`);
    if (result.cancelled) {
      setStatus("Copy cancelled. No files were copied.");
      return;
    }

    const copied = result.copiedFiles.length;
    const skipped = result.skippedFiles.length;
    const summary = [
      `Copied ${copied} LAZ ${copied === 1 ? "file" : "files"} to ${result.destination}.`,
      skipped ? `${skipped} existing files were left unchanged.` : "",
      result.errors.length ? `${result.errors.length} files could not be copied.` : "",
      result.folderOpened ? "The destination folder is open." : `Could not open the folder: ${result.folderOpenError}`,
    ]
      .filter(Boolean)
      .join(" ");
    const failed = result.errors.length > 0 || !result.folderOpened;
    setStatus(summary, failed, !failed);
  } catch (error) {
    setStatus(error.message || "Could not copy the selected LAZ files.", true);
  } finally {
    copyLazButton.disabled = !plan.files.length;
    copyLazButton.removeAttribute("aria-busy");
    copyLazLoading.hidden = true;
    copyLazButtonLabel.hidden = false;
  }
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  return `${value.toFixed(2)} ${units[unitIndex]}`;
}

function colorForName(name) {
  let hash = 0;
  for (let index = 0; index < name.length; index += 1) {
    hash = (hash * 31 + name.charCodeAt(index)) | 0;
  }
  return `hsl(${Math.abs(hash) % 360} 48% 39%)`;
}

function setBoxMode(enabled) {
  if (!map || boxModeEnabled === enabled) return;
  if (!enabled) {
    if (boxRectangle) boxRectangle.remove();
    boxRectangle = null;
    boxDrawing = null;
    drawingPointerId = null;
  }
  boxModeEnabled = enabled;
  map.dragging[enabled ? "disable" : "enable"]();
  map.getContainer().classList.toggle("box-selection-mode", enabled);
  drawBoxButton.classList.toggle("active", enabled);
  drawBoxButton.setAttribute("aria-pressed", String(enabled));
  drawBoxButton.textContent = enabled ? "Cancel box" : "▱  Draw selection box";
  selectionHint.textContent = enabled
    ? "Drag across the map to add all intersecting tiles."
    : "Click tiles to select them, or draw a box on the map.";
}

function pointToLatLng(event) {
  const rect = map.getContainer().getBoundingClientRect();
  return map.containerPointToLatLng(L.point(event.clientX - rect.left, event.clientY - rect.top));
}

function startBoxDrawing(event) {
  if (!boxModeEnabled || event.button !== 0 || event.target.closest(".leaflet-control")) return;
  event.preventDefault();
  event.stopPropagation();
  drawingPointerId = event.pointerId;
  const start = pointToLatLng(event);
  boxDrawing = { start, last: start, clientX: event.clientX, clientY: event.clientY };
  boxRectangle = L.rectangle(L.latLngBounds(start, start), {
    color: "#167c72",
    weight: 2,
    fillColor: "#4cae9c",
    fillOpacity: 0.14,
    dashArray: "5 4",
    interactive: false,
  }).addTo(map);
  if (map.getContainer().setPointerCapture) {
    map.getContainer().setPointerCapture(event.pointerId);
  }
}

function updateBoxDrawing(event) {
  if (!boxDrawing || event.pointerId !== drawingPointerId) return;
  event.preventDefault();
  event.stopPropagation();
  boxDrawing.last = pointToLatLng(event);
  boxRectangle.setBounds(L.latLngBounds(boxDrawing.start, boxDrawing.last));
}

function finishBoxDrawing(event) {
  if (!boxDrawing || event.pointerId !== drawingPointerId) return;
  event.preventDefault();
  event.stopPropagation();
  updateBoxDrawing(event);

  const bounds = boxRectangle.getBounds();
  const distance = Math.hypot(event.clientX - boxDrawing.clientX, event.clientY - boxDrawing.clientY);
  if (distance >= 6) {
    suppressTileClicksUntil = Date.now() + 250;
    selectTilesInBounds(bounds);
  }

  boxRectangle.remove();
  boxRectangle = null;
  boxDrawing = null;
  drawingPointerId = null;
  setBoxMode(false);
}

function cancelBoxDrawing(event) {
  if (!boxDrawing || event.pointerId !== drawingPointerId) return;
  if (boxRectangle) boxRectangle.remove();
  boxRectangle = null;
  boxDrawing = null;
  drawingPointerId = null;
  setBoxMode(false);
}

function setStatus(message, isError = false, isSuccess = false) {
  if (isError) console.error(message);
  else if (isSuccess) console.info(message);
}
