"""Static HTML map of a destination: places, POIs by kind, walking routes.

Base map: swisstopo national map (WMTS, EPSG:3857). Overlays come from the instance repo's
place files, `pois/pois.yml` and `pois/walks.yml`. No OpenSnowMap tiles (the maintainer
discourages third-party embedding).
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from . import pois as poi_mod
from . import walk as walk_mod
from .records import int_or_none, name_of, normalize_parking

SWISSTOPO_TILES = (
    "https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.pixelkarte-farbe/default/current/3857/"
    "{z}/{x}/{y}.jpeg"
)
ATTRIBUTION = (
    '© <a href="https://www.swisstopo.admin.ch/">swisstopo</a> | '
    '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a> (ODbL)'
)
LEAFLET = {
    "css": "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
    "css_sri": "sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=",
    "js": "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
    "js_sri": "sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=",
}
KIND_STYLE = {
    "lift-station": {"color": "#c0392b", "label": "Lift station"},
    "beginner-lift": {"color": "#f1948a", "label": "Beginner lift"},
    "funicular-station": {"color": "#8e44ad", "label": "Funicular"},
    "lift-top": {"color": "#a6acaf", "label": "Top / middle station", "dim": True},
    "boarding-point": {"color": "#c0392b", "label": "Lift (boarding point)"},
    "navette-stop": {"color": "#e67e22", "label": "Navette stop"},
    "bus-stop": {"color": "#f1c40f", "label": "Bus stop"},
    "rail-station": {"color": "#7f8c8d", "label": "Rail station"},
}
DEFAULT_STYLE = {"color": "#5d6d7e", "label": "Other"}
STATUS_COLOR = {"candidate": "#2471a3", "stayed": "#1e8449", "avoid": "#566573"}


def _parking_text(value: Any) -> str | None:
    try:
        parking = normalize_parking(value)
    except ValueError:
        return None
    if parking is None:
        return None
    if parking.get("kind") == "none" or parking.get("spaces") == 0:
        return "no parking"
    bits = [str(parking.get(k)) for k in ("spaces", "kind", "location") if parking.get(k)]
    return " ".join(bits) or "parking: yes"


def build_data(dest: Path, from_index: bool = False) -> dict[str, Any]:
    walks = walk_mod.load_walks(dest)
    summary = walk_mod.load_summary(dest)
    nearest: dict[tuple[str, str], dict[str, Any]] = {}
    for w in walks:
        key = (w["place"], w["poiKind"])
        if not isinstance(w.get("minutes"), int | float):
            continue  # null minutes: no route found
        if key not in nearest or w["minutes"] < nearest[key]["minutes"]:
            nearest[key] = w
    places = []
    for place in walk_mod.load_places(dest, from_index):
        slug = place["_slug"]
        places.append(
            {
                "slug": slug,
                "name": name_of(place) or slug,
                "lat": place["_geo"][0],
                "lon": place["_geo"][1],
                "beds": int_or_none(place.get("beds")),
                "bedrooms": int_or_none(place.get("bedrooms")),
                "parking": _parking_text(place.get("parking")),
                "status": place.get("status") or "candidate",
                "score": place.get("lastScore"),
                "toLift": (summary.get(slug) or {}).get("toLift"),
                "walks": {
                    kind: {
                        "poi": w["poi"],
                        "minutes": w["minutes"],
                        "ascentM": w.get("ascentM"),
                        "winter": w.get("winter"),
                        "atBoardingPoint": w.get("atBoardingPoint"),
                    }
                    for (p, kind), w in sorted(nearest.items())
                    if p == slug
                },
            }
        )
    return {
        "places": places,
        "pois": [
            {
                "kind": p["kind"],
                "name": p.get("name") or p["osmId"],
                "lat": p["geo"]["lat"],
                "lon": p["geo"]["lon"],
                "operator": p.get("operator"),
                "lines": p.get("lines"),
            }
            for p in poi_mod.load_pois(dest)
        ],
        "walks": [
            {"place": w["place"], "kind": w["poiKind"], "line": w["line"]}
            for w in nearest.values()
            if w.get("line")
        ],
        "kinds": {**KIND_STYLE, "_default": DEFAULT_STYLE},
        "statusColor": STATUS_COLOR,
    }


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<link rel="stylesheet" href="{css}" integrity="{css_sri}" crossorigin="">
<style>
  html, body, #map {{ height: 100%; margin: 0; font: 14px/1.4 system-ui, sans-serif; }}
  .legend {{ background: #fff; padding: 6px 8px; border-radius: 4px; }}
  .legend i {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%;
              margin-right: 6px; }}
  .popup td {{ padding: 0 6px 0 0; vertical-align: top; }}
</style>
</head>
<body>
<div id="map"></div>
<script src="{js}" integrity="{js_sri}" crossorigin=""></script>
<script id="trips-data" type="application/json">{data}</script>
<script>
const D = JSON.parse(document.getElementById("trips-data").textContent);
const map = L.map("map");
L.tileLayer({tiles}, {{maxZoom: 19, attribution: {attribution}}}).addTo(map);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}})[c]);
const kindStyle = k => D.kinds[k] || D.kinds._default;
const layers = {{}};
const bounds = [];
for (const [kind, style] of Object.entries(D.kinds)) layers[style.label] = L.layerGroup().addTo(map);
for (const p of D.pois) {{
  const style = kindStyle(p.kind);
  L.circleMarker([p.lat, p.lon], {{radius: style.dim ? 3 : 5, color: style.color, weight: style.dim ? 1 : 2,
      opacity: style.dim ? 0.5 : 1, fillOpacity: style.dim ? 0.3 : 0.8}})
    .bindPopup(`<b>${{esc(p.name)}}</b><br>${{esc(style.label)}}` +
               (p.operator ? `<br>${{esc(p.operator)}}` : "") +
               (p.lines ? `<br>${{esc(p.lines.join(", "))}}` : ""))
    .addTo(layers[style.label]);
}}
const routes = L.layerGroup().addTo(map);
for (const w of D.walks) {{
  L.polyline(w.line, {{color: kindStyle(w.kind).color, weight: 3, opacity: 0.7, dashArray: "4 4"}}).addTo(routes);
}}
const places = L.layerGroup().addTo(map);
for (const p of D.places) {{
  bounds.push([p.lat, p.lon]);
  const rows = Object.entries(p.walks).map(([kind, w]) =>
    `<tr><td>${{esc(kindStyle(kind).label)}}</td><td>${{esc(w.minutes)}} min` +
    (w.ascentM != null ? ` (+${{esc(w.ascentM)}} m)` : "") +
    `</td><td>${{esc(w.poi)}}${{w.atBoardingPoint ? " (at lift)" : ""}}${{w.winter === "groomed" ? "" : " *"}}</td></tr>`).join("");
  const t = p.toLift;
  const toLift = t ? `<b>To lift: ${{esc(t.minutes)}} min</b> ` + (t.via === "navette"
      ? `(walk ${{esc(t.walkMinutes)}} to ${{esc(t.to)}}, wait ~${{esc(t.waitMinutes)}}, ride ~${{esc(t.rideMinutes)}})`
      : `(walk to ${{esc(t.to)}})`) + "<br>" : "";
  const facts = [p.beds != null ? `${{p.beds}} beds` : null,
                 p.bedrooms != null ? `${{p.bedrooms}} bedrooms` : null,
                 p.parking, p.score != null ? `score ${{p.score}}` : null].filter(Boolean);
  L.circleMarker([p.lat, p.lon], {{radius: 9, color: "#000", weight: 1,
      fillColor: D.statusColor[p.status] || "#2471a3", fillOpacity: 0.95}})
    .bindPopup(`<div class="popup"><b>${{esc(p.name)}}</b> <small>(${{esc(p.status)}})</small><br>` +
               toLift + `${{esc(facts.join(" · "))}}<table>${{rows}}</table>` +
               (rows ? "<small>* winter clearing unverified</small>" : "") + "</div>")
    .addTo(places);
}}
for (const p of D.pois) bounds.push([p.lat, p.lon]);
if (bounds.length) map.fitBounds(bounds, {{padding: [20, 20]}}); else map.setView([46.8, 8.2], 8);
L.control.layers(null, {{"Places": places, "Walks": routes, ...layers}}).addTo(map);
const legend = L.control({{position: "bottomleft"}});
legend.onAdd = () => {{
  const div = L.DomUtil.create("div", "legend");
  div.innerHTML = Object.values(D.kinds).map(s => `<i style="background:${{s.color}}"></i>${{esc(s.label)}}`).join("<br>");
  return div;
}};
legend.addTo(map);
</script>
</body>
</html>
"""


def render(dest: Path, title: str | None = None, from_index: bool = False) -> str:
    data = build_data(dest, from_index)
    # JSON inside <script>: neutralise "</" so a value cannot close the tag.
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return _PAGE.format(
        title=html.escape(title or f"{dest.name} — places and walks"),
        css=LEAFLET["css"],
        css_sri=LEAFLET["css_sri"],
        js=LEAFLET["js"],
        js_sri=LEAFLET["js_sri"],
        data=payload,
        tiles=json.dumps(SWISSTOPO_TILES),
        attribution=json.dumps(ATTRIBUTION, ensure_ascii=False),
    )


def write(dest: Path, out: Path | None = None, from_index: bool = False) -> Path:
    path = out or dest / poi_mod.POIS_DIR / "map.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(dest, from_index=from_index), encoding="utf-8")
    return path
