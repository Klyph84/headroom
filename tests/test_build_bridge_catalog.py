import unittest

from scripts.build_bridge_catalog import (
    ChartCell,
    center_of_geometry,
    first_finite_number,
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

    def test_normalization_converts_only_known_meter_clearances(self):
        cell = ChartCell("NOAA ENC", "US5A", "https://charts.noaa.gov/ENCs/US5A.zip")
        feature = {
            "id": "bridge-1",
            "geometry": {"type": "LineString", "coordinates": [[-90, 38], [-90.1, 38.1]]},
            "properties": {
                "OBJNAM": "Example Bridge",
                "VERCLR": "10",
                "HUNITS": "1",
                "VERDAT": "local datum",
            },
        }

        normalized = normalize_feature(feature, cell)

        self.assertIsNotNone(normalized)
        assert normalized is not None
        self.assertEqual(normalized["properties"]["name"], "Example Bridge")
        self.assertEqual(normalized["properties"]["clearanceFt"], 32.81)
        self.assertEqual(normalized["properties"]["clearanceDatum"], "local datum")

        feature["properties"]["HUNITS"] = "2"
        normalized = normalize_feature(feature, cell)
        assert normalized is not None
        self.assertIsNone(normalized["properties"]["clearanceFt"])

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


if __name__ == "__main__":
    unittest.main()
