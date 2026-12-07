from contextlib import nullcontext

from hike_planner.network import rail

A, HALT, B, C = (1, 46.0, 7.0), (None, 46.05, 7.05), (2, 46.1, 7.1), (3, 46.2, 7.2)


def routed(monkeypatch, sections, nodes=None):
    rail._leg_path.cache_clear()
    monkeypatch.setattr(rail.store, "connect", lambda: nullcontext())
    monkeypatch.setattr(rail, "_nodes", lambda conn, uics: nodes or {1: 10, 2: 20, 3: 30})
    monkeypatch.setattr(rail, "_route", lambda conn, vias: sections)


def test_follows_the_tracks_and_skips_unknown_halts(monkeypatch):
    track = [[46.0, 7.0], [46.02, 7.08], [46.1, 7.1]]
    routed(monkeypatch, {1: (12_000, track)})
    assert rail.leg_path([A, HALT, B]) == [tuple(p) for p in track]


def test_falls_back_to_straight_lines_for_detours_and_gaps(monkeypatch):
    detour = [[46.0, 7.0], [47.0, 8.0], [46.1, 7.1]]
    routed(monkeypatch, {1: (200_000, detour)})  # pair 2 (B -> C) was not found at all
    assert rail.leg_path([A, B, C]) == [(46.0, 7.0), (46.1, 7.1), (46.2, 7.2)]
