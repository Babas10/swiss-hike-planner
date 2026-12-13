import json

import pytest

from hike_planner.web import map_style


def style(*ids):
    return {"version": 8, "sources": {}, "layers": [{"id": i, "type": "line"} for i in ids]}


def test_tune_drops_buildings_and_fades_roads():
    layers = (*map_style.DROP, *map_style.ROAD_LAYERS, *map_style.VECTOR_RELIEF)
    tuned = map_style.tune(style("background", *layers))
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


def test_tune_draws_the_relief_from_images_once():
    tuned = map_style.tune(
        style("background", *map_style.DROP, *map_style.ROAD_LAYERS, *map_style.VECTOR_RELIEF)
    )
    ids = [layer["id"] for layer in tuned["layers"]]
    assert ids.count("relief") == 1 and not set(ids) & map_style.VECTOR_RELIEF
    assert tuned["sources"]["relief_images"]["type"] == "raster"


def test_tune_loads_the_heavy_rock_layers_only_when_zoomed_in():
    base = style("background", *map_style.DROP, *map_style.ROAD_LAYERS, *map_style.VECTOR_RELIEF)
    base["layers"].append({"id": "hachure", "type": "fill", "source": "relief_v1.0.0"})
    hachure = next(layer for layer in map_style.tune(base)["layers"] if layer["id"] == "hachure")
    assert hachure["minzoom"] == map_style.DETAIL_ZOOM
