#!/usr/bin/env python3
"""
Build an interactive UK heat map of Smartphone Free Childhood Parent Pact sign-ups.

Downloads data from the SFC website's JS bundle, maps it to UK county boundaries,
and generates a self-contained HTML file with a Leaflet.js choropleth map.

Usage: python3 build_heatmap.py
Output: sfc-heatmap.html (open in browser)
"""

import urllib.request
import re
import json
import os
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# ─── Step 1: Download and extract pact data from app_embed.js ────────────────

def extract_pact_data():
    """Download the SFC JS bundle and extract region-level pact counts."""
    print("Downloading app_embed.js (~5.4 MB)...")
    url = "https://static.smartphonefreechildhood.org/app_embed.js"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    js_content = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", errors="replace")
    print(f"  Downloaded {len(js_content):,} bytes")

    # Extract region name and pact count pairs
    pattern = r'region:"([^"]*)",legacy_region_short:"([^"]*)",legacy_region_simple:"([^"]*)",pacts:(\d+)'
    matches = re.findall(pattern, js_content)

    if not matches:
        # Try alternative patterns the bundle might use
        pattern2 = r'region:\s*"([^"]+)"[^}]*?pacts:\s*(\d+)'
        matches2 = re.findall(pattern2, js_content)
        if matches2:
            regions = {}
            for name, pacts in matches2:
                regions[name] = int(pacts)
            print(f"  Extracted {len(regions)} regions (alt pattern)")
            return regions

        raise RuntimeError(
            "Could not extract pact data from app_embed.js. "
            "The data format may have changed."
        )

    regions = {}
    for name, short, simple, pacts in matches:
        regions[name] = int(pacts)

    print(f"  Extracted {len(regions)} regions, {sum(regions.values()):,} total pacts")
    return regions


# ─── Step 2: Download and simplify GeoJSON ───────────────────────────────────

def download_and_simplify_geojson():
    """Download UK ceremonial counties GeoJSON and simplify with mapshaper."""
    simplified_path = os.path.join(SCRIPT_DIR, "uk-counties-simplified.geojson")
    raw_path = os.path.join(SCRIPT_DIR, "uk-counties-raw.geojson")

    # Use pre-simplified file if it exists
    if os.path.exists(simplified_path):
        print(f"Loading cached simplified GeoJSON...")
        with open(simplified_path, "r") as f:
            geo = json.load(f)
        print(f"  {len(geo['features'])} features, {os.path.getsize(simplified_path):,} bytes")
        return geo

    # Download raw
    if not os.path.exists(raw_path):
        print("Downloading UK ceremonial counties GeoJSON (~10.9 MB)...")
        url = "https://raw.githubusercontent.com/evansd/uk-ceremonial-counties/master/uk-ceremonial-counties.geojson"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=120).read().decode("utf-8")
        print(f"  Downloaded {len(data):,} bytes")
        with open(raw_path, "w") as f:
            f.write(data)

    # Simplify with mapshaper (3% detail, ~255 KB output)
    print("Simplifying with mapshaper (3% detail)...")
    import subprocess
    result = subprocess.run(
        ["npx", "--yes", "mapshaper", raw_path,
         "-simplify", "dp", "3%", "keep-shapes",
         "-o", "format=geojson", f"precision=0.001", simplified_path],
        capture_output=True, text=True, timeout=120
    )
    if result.returncode != 0:
        raise RuntimeError(f"mapshaper failed: {result.stderr}")
    print(f"  Simplified to {os.path.getsize(simplified_path):,} bytes")

    with open(simplified_path, "r") as f:
        return json.load(f)


# ─── Step 3: Map SFC regions to GeoJSON counties ────────────────────────────

# Multiple SFC regions that merge into one GeoJSON county
MERGE_MAP = {
    "Greater London": [
        "London, Bromley", "London, Central", "London, East",
        "London, North West", "London, North", "London, South East",
        "London, South West", "London, West"
    ],
    "Greater Manchester": ["Greater Manchester", "Manchester"],
    "Somerset": ["Somerset", "Somerset, Bath"],
    "Durham": ["County Durham", "Tees Valley"],
}

# SFC regions with a single national total mapped to multiple GeoJSON sub-features
NATIONAL_REGIONS = {
    "Scotland": [
        "Central", "Dumfries and Galloway", "Eilean Siar", "Fife",
        "Grampian", "Highland", "Lothian", "Orkney Islands",
        "Scottish Borders", "Shetland Islands", "Strathclyde", "Tayside"
    ],
    "Wales": [
        "Clwyd", "Dyfed", "Gwent", "Gwynedd", "Mid Glamorgan",
        "Powys", "South Glamorgan", "West Glamorgan"
    ],
    "Northern Ireland": [
        "Antrim", "Armagh", "Down", "Fermanagh", "Londonderry", "Tyrone"
    ],
}

# Direct rename: SFC name -> GeoJSON name
RENAME_MAP = {
    "County Durham": "Durham",
}

# Regions with no GeoJSON boundary (omitted from map)
OMITTED = {"Channel Islands", "Isle of Man", "National (UK)"}


def map_data_to_geojson(sfc_data, geojson):
    """Attach pact data to GeoJSON features, returning annotated GeoJSON."""

    # Build county_name -> pacts lookup
    county_pacts = {}
    county_labels = {}  # Extra tooltip info

    # 1. Handle merged regions
    for geo_name, sfc_names in MERGE_MAP.items():
        total = sum(sfc_data.get(n, 0) for n in sfc_names)
        if total > 0:
            county_pacts[geo_name] = total
            parts = [f"{n}: {sfc_data.get(n, 0):,}" for n in sfc_names if sfc_data.get(n, 0) > 0]
            if len(parts) > 1:
                county_labels[geo_name] = " + ".join(parts)

    # 2. Handle national regions (Scotland, Wales, NI)
    for sfc_name, geo_counties in NATIONAL_REGIONS.items():
        pacts = sfc_data.get(sfc_name, 0)
        if pacts > 0:
            for county in geo_counties:
                county_pacts[county] = pacts
                county_labels[county] = f"{sfc_name} total (not broken down by sub-region)"

    # 3. Handle direct matches and renames
    # Get all GeoJSON county names
    geo_names = {f["properties"].get("county", f["properties"].get("name", ""))
                 for f in geojson["features"]}

    already_mapped = set()
    for geo_name, sfc_names in MERGE_MAP.items():
        already_mapped.update(sfc_names)
    already_mapped.update(NATIONAL_REGIONS.keys())
    already_mapped.update(OMITTED)

    for sfc_name, pacts in sfc_data.items():
        if sfc_name in already_mapped:
            continue

        # Try direct match
        if sfc_name in geo_names:
            county_pacts[sfc_name] = pacts
        # Try rename
        elif sfc_name in RENAME_MAP:
            county_pacts[RENAME_MAP[sfc_name]] = pacts
        else:
            print(f"  WARNING: No GeoJSON match for '{sfc_name}' ({pacts:,} pacts)")

    # Remove features with no county name (null entries in the GeoJSON)
    geojson["features"] = [
        f for f in geojson["features"]
        if f["properties"].get("county") is not None
    ]

    # Annotate GeoJSON features with pact data
    matched = 0
    unmatched = []
    for feature in geojson["features"]:
        name = feature["properties"].get("county", "")
        pacts = county_pacts.get(name, 0)
        feature["properties"]["pacts"] = pacts
        feature["properties"]["county_name"] = name
        if name in county_labels:
            feature["properties"]["label"] = county_labels[name]
        else:
            feature["properties"]["label"] = ""

        if pacts > 0:
            matched += 1
        else:
            unmatched.append(name or "(unnamed)")

    print(f"  Matched: {matched}/{len(geojson['features'])} features")
    if unmatched:
        print(f"  Unmatched GeoJSON features: {', '.join(unmatched)}")

    return geojson


# ─── Step 4: Generate interactive HTML ───────────────────────────────────────

def generate_html(geojson, sfc_data, output_path):
    """Generate a self-contained HTML file with Leaflet choropleth map."""

    total_pacts = sum(sfc_data.values())
    geojson_str = json.dumps(geojson, separators=(",", ":"))
    extraction_date = datetime.now().strftime("%d %B %Y")

    # Build the top regions list for the sidebar
    # Merge for display
    display_regions = {}
    merged_sources = set()
    for geo_name, sfc_names in MERGE_MAP.items():
        total = sum(sfc_data.get(n, 0) for n in sfc_names)
        if total > 0:
            display_regions[geo_name] = total
            merged_sources.update(sfc_names)

    for name, pacts in sfc_data.items():
        if name not in merged_sources and name not in OMITTED:
            display_regions[name] = pacts

    top_regions = sorted(display_regions.items(), key=lambda x: -x[1])[:15]
    top_regions_json = json.dumps(top_regions)

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>UK Parent Pact Sign-ups Heat Map</title>
    <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
          integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="" />
    <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
            integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }}

        #map {{ width: 100vw; height: 100vh; }}

        .info {{
            padding: 10px 14px;
            font-size: 14px;
            background: white;
            background: rgba(255,255,255,0.92);
            box-shadow: 0 1px 5px rgba(0,0,0,0.3);
            border-radius: 8px;
            line-height: 1.6;
            min-width: 200px;
        }}
        .info h4 {{
            margin: 0 0 5px;
            color: #333;
            font-size: 15px;
        }}
        .info .region-name {{
            font-size: 16px;
            font-weight: 700;
            color: #1a1a2e;
        }}
        .info .pact-count {{
            font-size: 22px;
            font-weight: 800;
            color: #e63946;
        }}
        .info .detail {{
            font-size: 11px;
            color: #666;
            margin-top: 4px;
        }}

        .header-panel {{
            padding: 14px 18px;
            background: rgba(255,255,255,0.95);
            box-shadow: 0 2px 8px rgba(0,0,0,0.2);
            border-radius: 10px;
            max-width: 320px;
        }}
        .header-panel h2 {{
            font-size: 17px;
            color: #1a1a2e;
            margin-bottom: 4px;
        }}
        .header-panel .total {{
            font-size: 26px;
            font-weight: 800;
            color: #e63946;
        }}
        .header-panel .subtitle {{
            font-size: 12px;
            color: #666;
            margin-top: 2px;
        }}
        .header-panel .top-list {{
            margin-top: 10px;
            font-size: 12px;
        }}
        .header-panel .top-list-item {{
            display: flex;
            justify-content: space-between;
            padding: 2px 0;
            border-bottom: 1px solid #f0f0f0;
        }}
        .header-panel .top-list-item .rank {{
            color: #999;
            width: 20px;
        }}
        .header-panel .top-list-item .name {{
            flex: 1;
            color: #333;
        }}
        .header-panel .top-list-item .count {{
            font-weight: 600;
            color: #e63946;
        }}

        .legend {{
            padding: 10px 14px;
            background: rgba(255,255,255,0.92);
            box-shadow: 0 1px 5px rgba(0,0,0,0.3);
            border-radius: 8px;
            line-height: 1.8;
            font-size: 12px;
        }}
        .legend h4 {{
            font-size: 13px;
            color: #333;
            margin-bottom: 5px;
        }}
        .legend i {{
            width: 18px;
            height: 14px;
            float: left;
            margin-right: 8px;
            border-radius: 2px;
            opacity: 0.85;
        }}
    </style>
</head>
<body>
    <div id="map"></div>
    <script>
        // ── Inline GeoJSON data ──
        const countiesGeo = {geojson_str};

        // ── Color scale (YlOrRd) ──
        function getColor(pacts) {{
            return pacts > 10000 ? '#67000d' :
                   pacts > 8000  ? '#a50f15' :
                   pacts > 5000  ? '#cb181d' :
                   pacts > 3000  ? '#ef3b2c' :
                   pacts > 2000  ? '#fb6a4a' :
                   pacts > 1000  ? '#fc9272' :
                   pacts > 500   ? '#fcbba1' :
                   pacts > 100   ? '#fee0d2' :
                   pacts > 0     ? '#fff5f0' :
                                   '#f7f7f7';
        }}

        function style(feature) {{
            return {{
                fillColor: getColor(feature.properties.pacts),
                weight: 1.5,
                opacity: 1,
                color: '#666',
                dashArray: '',
                fillOpacity: 0.8
            }};
        }}

        // ── Map ──
        const map = L.map('map', {{
            center: [54.5, -3.5],
            zoom: 6,
            zoomControl: true,
            attributionControl: true
        }});

        L.tileLayer('https://{{s}}.basemaps.cartocdn.com/light_nolabels/{{z}}/{{x}}/{{y}}{{r}}.png', {{
            attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>',
            subdomains: 'abcd',
            maxZoom: 15
        }}).addTo(map);

        // Add a label-only tile layer on top
        L.tileLayer('https://{{s}}.basemaps.cartocdn.com/light_only_labels/{{z}}/{{x}}/{{y}}{{r}}.png', {{
            subdomains: 'abcd',
            maxZoom: 15,
            pane: 'overlayPane'
        }}).addTo(map);

        // ── Info panel (hover) ──
        const info = L.control({{ position: 'topright' }});
        info.onAdd = function(map) {{
            this._div = L.DomUtil.create('div', 'info');
            this.update();
            return this._div;
        }};
        info.update = function(props) {{
            if (!props) {{
                this._div.innerHTML = '<h4>Parent Pact Sign-ups</h4><span style="color:#888">Hover over a county</span>';
                return;
            }}
            let html = '<div class="region-name">' + props.county_name + '</div>';
            if (props.pacts > 0) {{
                html += '<div class="pact-count">' + props.pacts.toLocaleString() + ' pacts</div>';
                if (props.label) {{
                    html += '<div class="detail">' + props.label + '</div>';
                }}
            }} else {{
                html += '<div style="color:#999">No data</div>';
            }}
            this._div.innerHTML = html;
        }};
        info.addTo(map);

        // ── GeoJSON layer with interactions ──
        let geojsonLayer;

        function highlightFeature(e) {{
            const layer = e.target;
            layer.setStyle({{
                weight: 3,
                color: '#333',
                dashArray: '',
                fillOpacity: 0.9
            }});
            layer.bringToFront();
            info.update(layer.feature.properties);
        }}

        function resetHighlight(e) {{
            geojsonLayer.resetStyle(e.target);
            info.update();
        }}

        function zoomToFeature(e) {{
            map.fitBounds(e.target.getBounds(), {{ padding: [50, 50] }});
        }}

        function onEachFeature(feature, layer) {{
            layer.on({{
                mouseover: highlightFeature,
                mouseout: resetHighlight,
                click: zoomToFeature
            }});
        }}

        geojsonLayer = L.geoJson(countiesGeo, {{
            style: style,
            onEachFeature: onEachFeature
        }}).addTo(map);

        // ── Header panel with top regions ──
        const header = L.control({{ position: 'topleft' }});
        header.onAdd = function(map) {{
            const div = L.DomUtil.create('div', 'header-panel');
            const topRegions = {top_regions_json};
            let listHtml = '';
            topRegions.forEach(function(item, i) {{
                listHtml += '<div class="top-list-item">' +
                    '<span class="rank">' + (i+1) + '.</span>' +
                    '<span class="name">' + item[0] + '</span>' +
                    '<span class="count">' + item[1].toLocaleString() + '</span>' +
                    '</div>';
            }});

            div.innerHTML = '<h2>Smartphone Free Childhood</h2>' +
                '<div style="font-size:13px;color:#555">Parent Pact Sign-ups by County</div>' +
                '<div class="total">{total_pacts:,} total pacts</div>' +
                '<div class="subtitle">Data extracted {extraction_date}</div>' +
                '<div class="top-list"><strong>Top 15 regions:</strong>' + listHtml + '</div>';

            // Prevent map interactions when scrolling the panel
            L.DomEvent.disableClickPropagation(div);
            L.DomEvent.disableScrollPropagation(div);
            return div;
        }};
        header.addTo(map);

        // ── Legend ──
        const legend = L.control({{ position: 'bottomright' }});
        legend.onAdd = function(map) {{
            const div = L.DomUtil.create('div', 'legend');
            const grades = [0, 100, 500, 1000, 2000, 3000, 5000, 8000, 10000];
            const labels = ['0', '100', '500', '1k', '2k', '3k', '5k', '8k', '10k+'];

            div.innerHTML = '<h4>Pacts signed</h4>';
            for (let i = 0; i < grades.length; i++) {{
                div.innerHTML +=
                    '<i style="background:' + getColor(grades[i] + 1) + '"></i> ' +
                    labels[i] + (labels[i + 1] ? ' &ndash; ' + labels[i + 1] + '<br>' : '+');
            }}
            return div;
        }};
        legend.addTo(map);
    </script>
</body>
</html>"""

    with open(output_path, "w") as f:
        f.write(html)

    size_mb = os.path.getsize(output_path) / (1024 * 1024)
    print(f"  Written {output_path} ({size_mb:.1f} MB)")


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    print("=" * 60)
    print("SFC Parent Pact Heat Map Builder")
    print("=" * 60)

    # Step 1: Extract pact data
    print("\n[1/4] Extracting pact data...")
    sfc_data = extract_pact_data()

    # Save intermediate data
    data_path = os.path.join(SCRIPT_DIR, "sfc_pact_data.json")
    with open(data_path, "w") as f:
        json.dump(sfc_data, f, indent=2, sort_keys=True)
    print(f"  Saved to {data_path}")

    # Step 2: Download and simplify GeoJSON
    print("\n[2/4] Processing GeoJSON boundaries...")
    geojson = download_and_simplify_geojson()

    # Step 3: Map data to GeoJSON
    print("\n[3/4] Mapping SFC regions to counties...")
    geojson = map_data_to_geojson(sfc_data, geojson)

    # Step 4: Generate HTML
    print("\n[4/4] Generating interactive map...")
    output_path = os.path.join(SCRIPT_DIR, "sfc-heatmap.html")
    generate_html(geojson, sfc_data, output_path)

    print("\n" + "=" * 60)
    print("DONE! Open sfc-heatmap.html in your browser.")
    print("=" * 60)


if __name__ == "__main__":
    main()
