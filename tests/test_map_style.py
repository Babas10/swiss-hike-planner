import json
import re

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


def test_the_served_styles_are_tuned():
    for edition in ("summer", "winter"):
        served = json.loads((map_style.OUT / f"{edition}.json").read_text())
        assert not {layer["id"] for layer in served["layers"]} & map_style.DROP


def places():
    """swisstopo's three place layers, as they come: dots that grow with the zoom."""
    dots = ["step", ["zoom"], "circle_4", 6, "circle_6", 10, "circle_8", 12, "circle_10"]
    return [
        {
            "id": name,
            "type": "symbol",
            "layout": {"icon-image": list(dots), "text-offset": ["literal", [0.3, 0.2]]},
            "paint": {"text-opacity": 1, "icon-opacity": 0},
        }
        for name in ("place_city", "place_town_village", "place_other")
    ]


def full_style():
    base = style(
        "background", *map_style.DROP, *map_style.ROAD_LAYERS, *map_style.VECTOR_RELIEF, "landcover"
    )
    base["layers"] += places()
    return base


def icon_at(layer, zoom, place_class):
    """The icon a place of `place_class` gets at `zoom`, read from the step and match."""
    step = layer["layout"]["icon-image"]
    value = ([step[2]] + [v for stop, v in zip(step[3::2], step[4::2]) if stop <= zoom])[-1]
    if isinstance(value, list) and value[0] == "match":
        pairs = list(zip(value[2:-1:2], value[3:-1:2]))
        return next(
            (v for k, v in pairs if place_class in ([k] if isinstance(k, str) else k)), value[-1]
        )
    return value


def test_cities_towns_and_villages_become_chalets_from_their_own_zoom():
    tuned = {layer["id"]: layer for layer in map_style.tune(full_style())["layers"]}
    city, town = tuned["place_city"], tuned["place_town_village"]
    assert icon_at(city, map_style.CITIES_ZOOM - 1, "city") == "circle_4"
    assert icon_at(city, map_style.CITIES_ZOOM, "city") == "hikerli-town"
    assert icon_at(town, map_style.TOWNS_ZOOM, "town") == "hikerli-town"
    assert icon_at(town, map_style.TOWNS_ZOOM, "village") == "circle_6"  # villages wait
    assert icon_at(town, map_style.VILLAGES_ZOOM, "village") == "hikerli-village"
    assert icon_at(tuned["place_other"], map_style.HAMLETS_ZOOM, "hamlet") == "hikerli-chalet"
    for layer in (city, town, tuned["place_other"]):
        assert icon_at(layer, map_style.BUILDINGS_ZOOM, "town") == ""  # the areas take over
        assert layer["paint"]["icon-opacity"] == layer["paint"]["text-opacity"]
    # MapLibre refuses a zoom step nested in another expression.
    assert json.dumps(town["layout"]["icon-image"]).count('["zoom"]') == 1
    assert json.dumps(town["layout"]["text-offset"]).count('["zoom"]') == 1


def test_names_that_move_around_their_point_keep_a_distance_on_every_side():
    base = full_style()
    town = next(layer for layer in base["layers"] if layer["id"] == "place_town_village")
    town["layout"]["text-radial-offset"] = 0.3
    tuned = next(
        layer for layer in map_style.tune(base)["layers"] if layer["id"] == "place_town_village"
    )
    radial = tuned["layout"]["text-radial-offset"]
    assert "text-offset" not in tuned["layout"]
    assert radial[2] == 0.3 and radial[-2:] == [map_style.BUILDINGS_ZOOM, 0.3]
    assert str(map_style.NAME_AROUND_TOWN) in json.dumps(radial)


def test_forests_get_firs_right_above_swisstopo_green():
    ids = [layer["id"] for layer in map_style.tune(full_style())["layers"]]
    assert ids[ids.index("landcover") + 1] == "forest_firs"


def test_winter_adds_snow_over_the_relief_and_snowy_firs():
    summer = map_style.tune(full_style())
    winter = map_style.winter(summer)
    ids = [layer["id"] for layer in winter["layers"]]
    assert ids[ids.index("relief") + 1] == "snow"
    assert winter["sources"]["elevation"]["type"] == "raster-dem"
    firs = next(layer for layer in winter["layers"] if layer["id"] == "forest_firs")
    assert firs["paint"]["fill-pattern"] == "hikerli-firs-snow"
    assert "snow" not in [layer["id"] for layer in summer["layers"]]  # summer is untouched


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


def test_chalets_fill_only_built_up_areas_and_churches_stay_under_the_names():
    base = full_style()
    base["layers"][1:1] = [
        {"id": "landuse", "type": "fill"},
        {"id": "contour_line_pt", "type": "symbol"},
    ]
    tuned = map_style.tune(base)["layers"]
    ids = [layer["id"] for layer in tuned]
    assert ids[ids.index("landuse") + 1 : ids.index("landuse") + 3] == [
        "village_area",
        "village_chalets",
    ]
    houses = next(layer for layer in tuned if layer["id"] == "village_chalets")
    assert houses["filter"] == ["==", ["get", "class"], "residential"]
    assert houses["paint"]["fill-pattern"][-1] == "hikerli-houses-fewer"
    snowy = next(
        layer
        for layer in map_style.winter(map_style.tune(base))["layers"]
        if layer["id"] == "village_chalets"
    )
    assert snowy["paint"]["fill-pattern"][-1] == "hikerli-houses-fewer-snow"
    assert ids.index("churches") < ids.index("contour_line_pt") < ids.index("place_town_village")


def test_winter_puts_snow_on_every_icon():
    winter = json.dumps(map_style.winter(map_style.tune(full_style())))
    icons = set(re.findall(r'"(hikerli-[a-z-]+)"', winter))
    assert icons and all(icon.endswith("-snow") for icon in icons)
