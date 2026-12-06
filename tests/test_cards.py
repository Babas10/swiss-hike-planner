from hike_planner.rag import cards, wikipedia


def make_route(**overrides) -> cards.Route:
    fields = {
        "id": "1.04",
        "route_number": 1,
        "title": "Via Alpina (Elm - Linthal)",
        "canton": "GL",
        "distance_km": 22.3,
        "ascent_m": 1572,
        "descent_m": 1885,
        "min_alt_m": 647,
        "max_alt_m": 2261,
        "hiking_time_min": 442,
        "start_lat": 46.92,
        "start_lon": 9.17,
        "end_lat": 46.89,
        "end_lon": 9.06,
        "source_url": "https://map.geo.admin.ch?ch.astra.wanderland=1.04",
    }
    fields.update(overrides)
    return cards.Route(**fields)


def test_card_has_stats_in_plain_words():
    card = cards.render_card(make_route())
    assert "# Via Alpina (Elm - Linthal)" in card
    assert "canton GL" in card
    assert "22.3 km, 1572 m up, 1885 m down" in card
    assert "7 h 22 min" in card


def test_card_merges_place_types_under_one_label():
    route = make_route(places={"Hauptgipfel": ["Gross Kärpf"], "Gipfel": ["Bützistock"]})
    card = cards.render_card(route)
    assert "- Peaks within about 2 km: Bützistock, Gross Kärpf" in card


def test_card_without_places_or_articles_has_no_empty_sections():
    card = cards.render_card(make_route())
    assert "## Along the way" not in card
    assert "## Nearby" not in card


def test_card_lists_wikipedia_extracts():
    article = wikipedia.Article(
        "Richetlipass", "Ein Pass.", "https://de.wikipedia.org/wiki/Richetlipass"
    )
    card = cards.render_card(make_route(articles=[article]))
    assert "- Richetlipass: Ein Pass." in card


def test_row_for_database_excludes_articles():
    row = make_route().to_row()
    assert "articles" not in row
    assert row["id"] == "1.04"


def test_wikipedia_language_follows_canton():
    assert wikipedia.language_for("VD") == "fr"
    assert wikipedia.language_for("TI") == "it"
    assert wikipedia.language_for("GR") == "de"
    assert wikipedia.language_for(None) == "de"
