from hike_planner.network import catalog


def test_canton_from_municipality_number():
    assert catalog.canton_for("261") == "ZH"  # Zürich
    assert catalog.canton_for("3851") == "GR"  # Davos
    assert catalog.canton_for("6300") == "VS"  # Zermatt
    assert catalog.canton_for("7001") is None  # Vaduz, Liechtenstein
    assert catalog.canton_for("") is None


def test_profiles_are_thinned_but_keep_both_ends():
    profile = [[i / 1000, 500 + i, 46.0, 7.0] for i in range(1001)]  # a point every metre
    thin = catalog._thin(profile)
    assert thin[0] == profile[0] and thin[-1] == profile[-1]
    assert 40 <= len(thin) <= 42  # one every 25 m
