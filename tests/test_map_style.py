import json

import pytest

from hike_planner.web import map_style


def style(*ids):
    return {"version": 8, "layers": [{"id": i, "type": "line"} for i in ids]}


def test_tune_drops_buildings_and_fades_roads():
    tuned = map_style.tune(style("background", *map_style.DROP, *map_style.ROAD_LAYERS))
    ids = [layer["id"] for layer in tuned["layers"]]
    assert "building" not in ids and "background" in ids
    road = next(layer for layer in tuned["layers"] if layer["id"] == "road_fill")
    assert road["paint"]["line-opacity"] == map_style.ROAD_OPACITY


def test_tune_fails_loudly_when_swisstopo_renames_a_layer():
    with pytest.raises(ValueError, match="renamed"):
        map_style.tune(style("background"))


def test_the_served_style_is_tuned():
    served = json.loads(map_style.OUT.read_text())
    assert not {layer["id"] for layer in served["layers"]} & map_style.DROP
