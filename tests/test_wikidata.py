from hike_planner.rag import wikidata

PASS = wikidata.KINDS["Q133056"]  # within 300 m, rank 0
MOUNTAIN = wikidata.KINDS["Q8502"]  # within 2 km, rank 1

# A straight east-west track near Elm, about 7.6 km long.
TRACK = [(46.9, 9.10 + i * 0.01) for i in range(11)]


def place(qid, kind, lat, lon, **titles):
    return wikidata.Place(qid, kind, lat, lon, titles or {"de": qid})


def test_pass_on_the_track_ranks_before_a_closer_mountain():
    index = wikidata.PlaceIndex(
        [
            place("mountain", MOUNTAIN, 46.901, 9.15),  # ~110 m away
            place("pass", PASS, 46.9015, 9.12),  # ~170 m away
        ]
    )
    assert [n.place.qid for n in index.near(TRACK)] == ["pass", "mountain"]


def test_each_kind_has_its_own_distance_limit():
    index = wikidata.PlaceIndex(
        [
            place("far pass", PASS, 46.905, 9.15),  # ~560 m: too far for a pass
            place("far mountain", MOUNTAIN, 46.915, 9.15),  # ~1.7 km: still in view
            place("too far mountain", MOUNTAIN, 46.93, 9.15),  # ~3.3 km
        ]
    )
    assert [n.place.qid for n in index.near(TRACK)] == ["far mountain"]


def test_limit_keeps_the_most_interesting_places():
    places = [place(f"m{i}", MOUNTAIN, 46.9 + i * 0.001, 9.15) for i in range(10)]
    assert len(wikidata.PlaceIndex(places).near(TRACK, limit=4)) == 4


def test_title_prefers_the_requested_language_then_german():
    lake = place("Q1", MOUNTAIN, 46.0, 7.0, de="Genfersee", fr="Léman")
    assert lake.title_for("fr") == ("fr", "Léman")
    assert lake.title_for("it") == ("de", "Genfersee")
    assert place("Q2", MOUNTAIN, 46.0, 7.0, it="Lago Maggiore").title_for("de") == (
        "it",
        "Lago Maggiore",
    )
