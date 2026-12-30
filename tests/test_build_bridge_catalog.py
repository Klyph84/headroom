import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.build_bridge_catalog import (
    ChartCell,
    build_pool_station_catalog,
    chart_height_unit,
    center_of_geometry,
    first_finite_number,
    height_unit,
    normalize_feature,
    parse_ienc_catalog,
    parse_noaa_catalog,
    validate_chart_url,
)


class BridgeCatalogTests(unittest.TestCase):
    def test_noaa_catalog_keeps_only_active_cells_with_download_urls(self):
        catalog = b"""<root>
          <cell><name>US5A</name><status>Active</status>
            <zipfile_location>https://charts.noaa.gov/ENCs/US5A.zip</zipfile_location>
          </cell>
          <cell><name>US5B</name><status>Cancelled</status>
            <zipfile_location>https://charts.noaa.gov/ENCs/US5B.zip</zipfile_location>
          </cell>
        </root>"""

        self.assertEqual(
            parse_noaa_catalog(catalog),
            [ChartCell("NOAA ENC", "US5A", "https://charts.noaa.gov/ENCs/US5A.zip")],
        )

    def test_ienc_catalog_reads_s57_download_location(self):
        catalog = b"""<Products><Cell>
          <name>U37OH</name><s57_file>
            <location>https://ienccloud.us/charts/U37OH.zip</location>
          </s57_file>
        </Cell></Products>"""

        self.assertEqual(
            parse_ienc_catalog(catalog),
            [ChartCell("USACE IENC", "U37OH", "https://ienccloud.us/charts/U37OH.zip")],
        )

    def test_normalization_uses_chart_units_for_clearance_conversion(self):
        cell = ChartCell("NOAA ENC", "US5A", "https://charts.noaa.gov/ENCs/US5A.zip")
        feature = {
            "id": "bridge-1",
            "geometry": {"type": "LineString", "coordinates": [[-90, 38], [-90.1, 38.1]]},
            "properties": {
                "OBJNAM": "Example Bridge",
                "VERCLR": "10",
                "HUNITS": "2",
                "VERDAT": "local datum",
            },
        }

        normalized = normalize_feature(feature, cell, "m")

        self.assertIsNotNone(normalized)
        assert normalized is not None
        self.assertEqual(normalized["properties"]["name"], "Example Bridge")
        self.assertEqual(normalized["properties"]["clearanceFt"], 32.81)
        self.assertEqual(normalized["properties"]["clearanceUnit"], "m")
        self.assertEqual(normalized["properties"]["clearanceDatum"], "local datum")

        normalized = normalize_feature(feature, cell, "ft")
        assert normalized is not None
        self.assertEqual(normalized["properties"]["clearanceFt"], 10)
        self.assertEqual(normalized["properties"]["clearanceUnit"], "ft")

    def test_unknown_chart_units_keep_clearance_unknown(self):
        cell = ChartCell("NOAA ENC", "US5A", "https://charts.noaa.gov/ENCs/US5A.zip")
        feature = {
            "geometry": {"type": "Point", "coordinates": [-90, 38]},
            "properties": {"VERCLR": "10", "HUNITS": "1"},
        }

        normalized = normalize_feature(feature, cell)

        self.assertIsNotNone(normalized)
        assert normalized is not None
        self.assertIsNone(normalized["properties"]["clearanceFt"])
        self.assertEqual(normalized["properties"]["clearanceUnit"], "unknown")
        self.assertEqual(normalized["properties"]["name"], "")

    def test_height_unit_maps_only_supported_chart_codes(self):
        self.assertEqual(height_unit(1), "m")
        self.assertEqual(height_unit("2"), "ft")
        self.assertIsNone(height_unit("3"))
        self.assertIsNone(height_unit(None))

    def test_chart_unit_reads_dspm_then_falls_back_to_m_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary)
            source_path = workdir / "chart.000"

            def export_metadata(command, **_kwargs):
                output_path = Path(command[3])
                layer = command[-1]
                code = 3 if layer == "DSID" else 2
                output_path.write_text(
                    json.dumps(
                        {
                            "features": [
                                {
                                    "properties": {
                                        "DSPM_HUNI" if layer == "DSID" else "HUNITS": code
                                    }
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, stderr="")

            with patch(
                "scripts.build_bridge_catalog.subprocess.run",
                side_effect=export_metadata,
            ) as run:
                unit = chart_height_unit(
                    source_path, ["BRIDGE", "DSID", "M_UNIT"], "ogr2ogr", workdir
                )

        self.assertEqual(unit, "ft")
        self.assertEqual(run.call_count, 2)

    def test_non_https_or_non_authority_downloads_are_rejected(self):
        validate_chart_url("https://www.charts.noaa.gov/ENCs/US5A.zip")
        with self.assertRaises(ValueError):
            validate_chart_url("http://charts.noaa.gov/ENCs/US5A.zip")
        with self.assertRaises(ValueError):
            validate_chart_url("https://example.com/US5A.zip")

    def test_center_of_geometry_uses_all_coordinates(self):
        center = center_of_geometry(
            {"type": "MultiLineString", "coordinates": [[[-90, 38], [-92, 40]]]}
        )
        self.assertEqual(center, (-91.0, 39.0))

    def test_location_falls_back_when_primary_coordinates_are_null(self):
        self.assertEqual(first_finite_number(None, "38.5"), 38.5)
        self.assertEqual(first_finite_number("", "not-a-number"), None)

    def test_pool_catalog_keeps_working_offices_when_one_request_fails(self):
        def catalog_entries(dataset, office, like):
            if office == "BAD":
                raise RuntimeError("HTTP 500")
            if dataset == "LOCATIONS":
                return [{"name": "POOL1-Pool", "latitude": 38.0, "longitude": -90.0}]
            if "Stage" in like:
                return [{"name": "POOL1-Pool.Stage.Inst.1Hour.0.0.TELEMETRY"}]
            return []

        with (
            patch(
                "scripts.build_bridge_catalog.fetch_json",
                return_value={"offices": [{"name": "BAD"}, {"name": "GOOD"}]},
            ),
            patch(
                "scripts.build_bridge_catalog.cwms_catalog_entries",
                side_effect=catalog_entries,
            ) as catalog_entries_mock,
        ):
            stations, errors = build_pool_station_catalog()

        self.assertEqual(len(stations), 1)
        self.assertEqual(stations[0]["office"], "GOOD")
        self.assertEqual(len(errors), 1)
        self.assertIn("BAD", errors[0])
        self.assertEqual(
            [
                call.args[2]
                for call in catalog_entries_mock.call_args_list
                if call.args[0] == "TIMESERIES"
            ],
            [r".*Pool.*\.Stage\.Inst\..*"],
        )


if __name__ == "__main__":
    unittest.main()
