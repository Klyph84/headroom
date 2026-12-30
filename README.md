# Headroom

Location-based bridge-clearance planning for U.S. navigable waters. The app searches
locally around the device's location and displays bridge features found in NOAA
Electronic Navigational Charts (ENCs) and USACE Inland ENCs (IENCs). The chart
catalog is rebuilt monthly by GitHub Actions and can also be rebuilt with the
workflow's manual dispatch.

## Data and limitations

- Chart cells and bridge attributes come from the NOAA ENC and USACE IENC product
  catalogs. Coverage and attributes vary by chart; this is not a complete or
  authoritative bridge inventory. When the chart has no bridge name, the app shows
  that explicitly along with the chart-cell and feature references and coordinates.
- Clearance is converted using the chart's S-57 `DSPM_HUNI` metadata, falling back
  to `M_UNIT.HUNITS` when available. Metres are converted to feet, charted feet are
  shown as feet, and unsupported or missing units remain unknown.
- Live readings are fetched from USACE CWMS for nearby pool-elevation stations.
  Coastal and Great Lakes live water levels are not included. A nearby gauge is not
  automatically assumed to represent the selected bridge's pool. If CWMS catalog
  requests fail, bridge results still publish and the app warns that the gauge list
  may be incomplete.
- The calculator requires the operator to provide the project-pool reference and
  confirm that the live reading, bridge clearance, and reference use the same
  vertical datum. Unknown values must be resolved from authoritative local sources.
- Geolocation is requested only after the user acts, and bridge filtering happens
  in the browser. Coordinates are not sent to the catalog builder; map tile providers
  receive requests for the displayed area.

The app is a planning aid, not a substitute for current navigation charts, gauge
information, or direct verification with the relevant waterway authority.
