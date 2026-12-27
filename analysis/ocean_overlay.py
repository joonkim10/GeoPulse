"""Optional display-only ocean positions for verified map relationships."""
import json
from pathlib import Path

from analysis.virtual_ocean_nodes import ocean_predicate, place_nodes

OCEAN_PATH = Path(__file__).resolve().parent / "resources" / "ne_110m_ocean.geojson"

def build_ocean_overlay(frontend_events, events, relationships, ocean=None):
    """Keep actual locations unchanged. Return virtual positions in a separate field."""
    real = {e["id"]: tuple(e["coords"]) for e in frontend_events}
    sources = {e["event_id"]: e for e in events}
    edges = []
    seen = set()
    for row in relationships:
        a, b = row.get("event_a_id"), row.get("event_b_id")
        if not a or not b or a == b or a not in sources or b not in sources:
            continue
        key = tuple(sorted((a, b)))
        if key not in seen:
            edges.append((a, b))
            seen.add(key)
    if not edges or all(a in real and b in real for a, b in edges):
        return {"schema_version": 1, "nodes": [], "unplaced_event_ids": []}
    if ocean is None:
        ocean = ocean_predicate(json.loads(OCEAN_PATH.read_text(encoding="utf-8")))
    positions, missing = place_nodes(real, edges, ocean)
    nodes = []
    for event_id, coords in sorted(positions.items()):
        event = sources[event_id]
        nodes.append({
            "id": event_id, "coords": list(coords),
            "coordinate_type": "virtual_ocean", "is_actual_location": False,
            "title": str(event.get("title") or ""),
            "summary": str(event.get("summary") or ""),
        })
    return {"schema_version": 1, "nodes": nodes, "unplaced_event_ids": missing}
