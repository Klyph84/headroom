#!/usr/bin/env python3
"""Build a compact bridge catalog from NOAA ENC and USACE IENC chart cells."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree

NOAA_CATALOG = "https://charts.noaa.gov/ENCs/ENCProdCat.xml"
IENC_CATALOG = "https://ienccloud.us/ienc/products/catalog/IENCU37ProductsCatalog.xml"
CWMS_API = "https://cwms-data.usace.army.mil/cwms-data"
ALLOWED_CHART_HOSTS = {"charts.noaa.gov", "www.charts.noaa.gov", "ienccloud.us"}
METERS_TO_FEET = 3.28084


@dataclass(frozen=True)
class ChartCell:
    source: str
    name: str
    url: str


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def child_text(node: ElementTree.Element, name: str) -> str:
    for child in node.iter():
        if child is not node and local_name(child.tag).casefold() == name.casefold():
            return (child.text or "").strip()
    return ""


def parse_noaa_catalog(xml: bytes) -> list[ChartCell]:
    root = ElementTree.fromstring(xml)
    cells = []
    for cell in root.iter():
        if local_name(cell.tag).casefold() != "cell":
            continue
        if child_text(cell, "status").casefold() != "active":
            continue
        name = child_text(cell, "name")
        url = child_text(cell, "zipfile_location")
        if name and url:
            cells.append(ChartCell("NOAA ENC", name, url))
    return cells


def parse_ienc_catalog(xml: bytes) -> list[ChartCell]:
    root = ElementTree.fromstring(xml)
    cells = []
    for cell in root.iter():
        if local_name(cell.tag).casefold() != "cell":
            continue
        name = child_text(cell, "name")
        file_node = next(
            (
                node
                for node in cell.iter()
                if local_name(node.tag).casefold() == "s57_file"
            ),
            None,
        )
        url = child_text(file_node, "location") if file_node is not None else ""
        if name and url:
            cells.append(ChartCell("USACE IENC", name, url))
    return cells


def validate_chart_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_CHART_HOSTS:
        raise ValueError(f"Untrusted chart download URL: {url}")


def fetch_bytes(url: str, attempts: int = 3) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "HeadroomBridgeCatalog/1.0"}
    )
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return response.read()
        except (OSError, TimeoutError) as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(2**attempt)
    raise RuntimeError(f"Could not download {url}") from last_error


def fetch_json(url: str, attempts: int = 3) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json;version=2",
            "User-Agent": "HeadroomBridgeCatalog/1.0",
        },
    )
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read(500).decode("utf-8", errors="replace").strip()
            last_error = RuntimeError(
                f"CWMS HTTP {error.code} for {url}"
                + (f": {detail}" if detail else "")
            )
            if error.code < 500 or attempt + 1 == attempts:
                raise last_error from error
        except (OSError, TimeoutError, ValueError) as error:
            last_error = RuntimeError(f"CWMS response failed for {url}: {error}")
            if attempt + 1 == attempts:
                raise last_error from error
        time.sleep(2**attempt)
    raise RuntimeError(f"CWMS request failed for {url}") from last_error


def parse_offices(payload: Any) -> list[str]:
    if isinstance(payload, dict):
        offices = payload.get("offices") or payload.get("entries") or payload.get("office")
    else:
        offices = payload
    if not isinstance(offices, list):
        raise ValueError("CWMS offices response does not contain an office list.")
    ids = []
    for office in offices:
        if isinstance(office, dict):
            name = office.get("name") or office.get("office-id")
            if isinstance(name, str) and name:
                ids.append(name)
    if not ids:
        raise ValueError("CWMS offices response contains no office IDs.")
    return sorted(set(ids))


def cwms_catalog_entries(dataset: str, office: str, like: str) -> list[dict[str, Any]]:
    entries = []
    page = None
    while True:
        query = urllib.parse.urlencode(
            {"office": office, "page-size": "5000", "like": like, **({"page": page} if page else {})}
        )
        response = fetch_json(f"{CWMS_API}/catalog/{dataset}?{query}")
        if not isinstance(response, dict) or not isinstance(response.get("entries"), list):
            raise ValueError(f"CWMS {dataset} catalog for {office} has no entries list.")
        entries.extend(entry for entry in response["entries"] if isinstance(entry, dict))
        page = response.get("next-page")
        if not page:
            return entries


def build_pool_station_catalog() -> tuple[list[dict[str, Any]], list[str]]:
    errors = []
    try:
        offices = parse_offices(fetch_json(f"{CWMS_API}/offices?has-data=true"))
    except (OSError, TimeoutError, ValueError, RuntimeError) as error:
        message = f"CWMS offices catalog unavailable: {error}"
        print(message, flush=True)
        return [], [message]

    stations: dict[tuple[str, str], dict[str, Any]] = {}
    for office in offices:
        try:
            locations = cwms_catalog_entries("LOCATIONS", office, ".*")
        except (OSError, TimeoutError, ValueError, RuntimeError) as error:
            message = f"CWMS LOCATIONS catalog unavailable for {office}: {error}"
            print(message, flush=True)
            errors.append(message)
            continue
        locations_by_name = {
            str(location.get("name")): location
            for location in locations
            if location.get("name")
        }
        pattern = r".*Pool.*\.Stage\.Inst\..*"
        try:
            series_entries = cwms_catalog_entries("TIMESERIES", office, pattern)
        except (OSError, TimeoutError, ValueError, RuntimeError) as error:
            message = (
                f"CWMS TIMESERIES catalog unavailable for {office} "
                f"({pattern}): {error}"
            )
            print(message, flush=True)
            errors.append(message)
            continue
        for series in series_entries:
            series_name = str(series.get("name") or "")
            location_name = series_name.split(".", 1)[0]
            if "pool" not in location_name.casefold():
                continue
            location = locations_by_name.get(location_name)
            if not location:
                continue
            latitude = first_finite_number(
                location.get("latitude"), location.get("published-latitude")
            )
            longitude = first_finite_number(
                location.get("longitude"), location.get("published-longitude")
            )
            if latitude is None or longitude is None:
                continue
            key = (office, series_name)
            stations[key] = {
                "office": office,
                "series": series_name,
                "name": str(
                    location.get("public-name")
                    or location.get("long-name")
                    or location_name
                ),
                "latitude": latitude,
                "longitude": longitude,
                "kind": "pool",
                "verticalDatum": str(
                    location.get("vertical-datum") or ""
                ).strip()
                or None,
            }
    return (
        sorted(stations.values(), key=lambda station: (station["office"], station["series"])),
        errors,
    )


def safe_extract(archive: zipfile.ZipFile, destination: Path) -> None:
    root = destination.resolve()
    for member in archive.infolist():
        target = (destination / member.filename).resolve()
        if root not in target.parents and target != root:
            raise ValueError(f"Unsafe path in chart archive: {member.filename}")
    archive.extractall(destination)


def iter_coordinate_pairs(coordinates: Any) -> Iterable[tuple[float, float]]:
    if not isinstance(coordinates, list):
        return
    if (
        len(coordinates) >= 2
        and isinstance(coordinates[0], (int, float))
        and isinstance(coordinates[1], (int, float))
    ):
        yield float(coordinates[0]), float(coordinates[1])
        return
    for child in coordinates:
        yield from iter_coordinate_pairs(child)


def center_of_geometry(geometry: dict[str, Any] | None) -> tuple[float, float] | None:
    if not geometry:
        return None
    points = list(iter_coordinate_pairs(geometry.get("coordinates")))
    if not points:
        return None
    longitude = sum(point[0] for point in points) / len(points)
    latitude = sum(point[1] for point in points) / len(points)
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return longitude, latitude


def finite_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def first_finite_number(*values: Any) -> float | None:
    return next(
        (number for value in values if (number := finite_number(value)) is not None),
        None,
    )


def height_unit(value: Any) -> str | None:
    unit_code = str(value or "").strip()
    return {"1": "m", "2": "ft"}.get(unit_code)


def chart_height_unit(
    source_path: Path, layer_names: list[str], ogr2ogr: str, workdir: Path
) -> str | None:
    for layer_name, field_name in (("DSID", "DSPM_HUNI"), ("M_UNIT", "HUNITS")):
        if not any(name.casefold() == layer_name.casefold() for name in layer_names):
            continue
        output_path = workdir / f"{source_path.stem}-{layer_name.lower()}.geojson"
        converted = subprocess.run(
            [
                ogr2ogr,
                "-f",
                "GeoJSON",
                str(output_path),
                "-oo",
                "UPDATES=APPLY",
                str(source_path),
                layer_name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if converted.returncode:
            raise RuntimeError(
                f"ogr2ogr failed reading {layer_name} metadata for "
                f"{source_path.name}: {converted.stderr.strip()}"
            )
        metadata = json.loads(output_path.read_text(encoding="utf-8"))
        for feature in metadata.get("features", []):
            properties = {
                str(key).upper(): value
                for key, value in (feature.get("properties") or {}).items()
            }
            unit = height_unit(properties.get(field_name))
            if unit:
                return unit
    return None


def normalize_feature(
    feature: dict[str, Any], cell: ChartCell, chart_unit: str | None = None
) -> dict[str, Any] | None:
    center = center_of_geometry(feature.get("geometry"))
    if center is None:
        return None
    properties = {
        str(key).upper(): value
        for key, value in (feature.get("properties") or {}).items()
    }
    raw_clearance = finite_number(properties.get("VERCLR"))
    units = chart_unit if chart_unit in {"m", "ft"} else None
    clearance_ft = None
    if raw_clearance is not None and units == "m":
        clearance_ft = raw_clearance * METERS_TO_FEET
    elif raw_clearance is not None and units == "ft":
        clearance_ft = raw_clearance
    name = str(
        properties.get("OBJNAM")
        or properties.get("NOBJNM")
        or properties.get("NAME")
        or ""
    ).strip()
    feature_id = str(properties.get("LNAM") or feature.get("id") or "").strip()
    identity = feature_id or f"{name}:{center[0]:.5f}:{center[1]:.5f}"
    return {
        "type": "Feature",
        "id": f"{cell.source}:{identity}",
        "geometry": {"type": "Point", "coordinates": [center[0], center[1]]},
        "properties": {
            "name": name,
            "source": cell.source,
            "chartCell": cell.name,
            "chartFeatureId": feature_id or None,
            "clearanceFt": round(clearance_ft, 2) if clearance_ft is not None else None,
            "clearanceRaw": raw_clearance,
            "clearanceUnit": units or "unknown",
            "clearanceDatum": str(properties.get("VERDAT") or "").strip() or None,
        },
    }


def bridge_features_from_cell(
    cell: ChartCell, ogrinfo: str, ogr2ogr: str
) -> list[dict[str, Any]]:
    validate_chart_url(cell.url)
    with tempfile.TemporaryDirectory(prefix="headroom-chart-") as temporary:
        workdir = Path(temporary)
        archive_path = workdir / "chart.zip"
        archive_path.write_bytes(fetch_bytes(cell.url))
        with zipfile.ZipFile(archive_path) as archive:
            safe_extract(archive, workdir / "chart")
        cell_files = list((workdir / "chart").rglob("*.000"))
        features = []
        for source_path in cell_files:
            info = subprocess.run(
                [ogrinfo, "-ro", "-q", str(source_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if info.returncode:
                raise RuntimeError(
                    f"ogrinfo failed for {cell.name}: {info.stderr.strip()}"
                )
            layer_names = re.findall(r"^\s*\d+:\s*([^\s(]+)", info.stdout, re.MULTILINE)
            if not any(name.casefold() == "bridge" for name in layer_names):
                continue
            chart_unit = chart_height_unit(source_path, layer_names, ogr2ogr, workdir)
            output_path = workdir / f"{source_path.stem}.geojson"
            converted = subprocess.run(
                [
                    ogr2ogr,
                    "-f",
                    "GeoJSON",
                    str(output_path),
                    "-oo",
                    "UPDATES=APPLY",
                    str(source_path),
                    "BRIDGE",
                    "-t_srs",
                    "EPSG:4326",
                    "-lco",
                    "RFC7946=YES",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if converted.returncode:
                raise RuntimeError(
                    f"ogr2ogr failed for {cell.name}: {converted.stderr.strip()}"
                )
            data = json.loads(output_path.read_text(encoding="utf-8"))
            features.extend(
                normalized
                for feature in data.get("features", [])
                if (
                    normalized := normalize_feature(feature, cell, chart_unit)
                ) is not None
            )
        return features


def build_catalog(
    output: Path, ogrinfo: str, ogr2ogr: str, workers: int, station_output: Path
) -> None:
    noaa_cells = parse_noaa_catalog(fetch_bytes(NOAA_CATALOG))
    ienc_cells = parse_ienc_catalog(fetch_bytes(IENC_CATALOG))
    cells = noaa_cells + ienc_cells
    if not cells:
        raise RuntimeError("The NOAA and USACE catalogs contained no chart cells.")

    unique_features: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(bridge_features_from_cell, cell, ogrinfo, ogr2ogr): cell
            for cell in cells
        }
        for index, future in enumerate(concurrent.futures.as_completed(futures), 1):
            cell = futures[future]
            for feature in future.result():
                unique_features[feature["id"]] = feature
            if index % 100 == 0 or index == len(cells):
                print(f"Processed {index}/{len(cells)} chart cells", flush=True)
    if not unique_features:
        raise RuntimeError(
            "No bridge features were extracted from the NOAA or USACE chart cells."
        )
    pool_stations, pool_station_errors = build_pool_station_catalog()

    catalog = {
        "type": "FeatureCollection",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "sources": [
            {"name": "NOAA ENC", "catalog": NOAA_CATALOG, "cells": len(noaa_cells)},
            {"name": "USACE IENC", "catalog": IENC_CATALOG, "cells": len(ienc_cells)},
        ],
        "features": sorted(unique_features.values(), key=lambda item: item["id"]),
    }
    stations = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": f"{CWMS_API}/",
        "stations": pool_stations,
        "errors": pool_station_errors,
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output.with_name(output.name + ".tmp")
    temporary_output.write_text(
        json.dumps(catalog, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary_output, output)
    print(f"Wrote {len(catalog['features'])} bridge features to {output}")

    station_output.parent.mkdir(parents=True, exist_ok=True)
    temporary_stations = station_output.with_name(station_output.name + ".tmp")
    temporary_stations.write_text(
        json.dumps(stations, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary_stations, station_output)
    print(f"Wrote {len(stations['stations'])} CWMS stations to {station_output}")
    if pool_station_errors:
        print(
            f"CWMS pool-station catalog is partial; "
            f"{len(pool_station_errors)} catalog requests failed.",
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/bridges.geojson"))
    parser.add_argument("--stations-output", type=Path, default=Path("data/pool-stations.json"))
    parser.add_argument("--ogrinfo", default="ogrinfo")
    parser.add_argument("--ogr2ogr", default="ogr2ogr")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    build_catalog(
        args.output, args.ogrinfo, args.ogr2ogr, args.workers, args.stations_output
    )


if __name__ == "__main__":
    main()
