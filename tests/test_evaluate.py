from hike_planner import evaluate

ROUTE = {
    "id": "gen-1", "title": "Fergenfurgga", "canton": "GR", "distance_km": 14.1,
    "ascent_m": 1373, "descent_m": 1290, "max_alt_m": 2651, "hiking_time_min": 337,
    "start_lat": 46.8, "start_lon": 9.9, "end_lat": 46.81, "end_lon": 9.91,
    "trails": {"0": 5000, "1": 9000},
    "card": "A hike to Fergenfurgga (pass, 2651 m). Trails: mountain trail (red-white) 9.0 km.\n"
    "- Peaks within about 2 km: Piz Linard (3410 m)",
}  # fmt: skip


def test_true_figures_pass_the_fact_check():
    why = "5h37 and +1,373 m over the 2651 m pass, 14.1 km, past Piz Linard (3410 m), 2h05 from Zürich."
    checked, wrong = evaluate.check_facts(why, ROUTE, travel_min=125)
    assert (checked, wrong) == (6, [])


def test_invented_figures_are_caught():
    why = "A gentle 3h30 walk with only 800 m of climb over 21 km."
    _, wrong = evaluate.check_facts(why, ROUTE, travel_min=None)
    assert sorted(wrong) == ["21 km", "3h30", "800 m"]


def test_constraints_are_checked_against_the_data():
    case = evaluate.Case(id="t", question="?", max_hours=5, min_ascent_m=1000, max_trail="hiking")
    check = evaluate.check_option(case, {"id": "gen-1", "title": "F", "why": ""}, ROUTE, None)
    assert check.failures == ["walk 337 min > 5 h", "uses mountain trail (red-white) 9.0 km"]


def test_french_decimals_and_rounded_hours():
    why = "14,1 km, environ 5,5 h de marche; about 6 hours with breaks."
    checked, wrong = evaluate.check_facts(why, ROUTE, travel_min=None)
    assert (checked, wrong) == (3, [])


def test_margins_and_trail_lengths_are_not_flagged():
    why = "9.0 km of red-white trail; back in Zürich at 15:10 with 2h50 to spare."
    checked, wrong = evaluate.check_facts(why, ROUTE, travel_min=None)
    assert (checked, wrong) == (1, [])


def test_a_late_option_is_fine_when_the_explanation_says_so():
    assert evaluate.mentions_time("the 18:00 return in Bern is not realistic", "18:00")
    assert evaluate.mentions_time("you would miss the 6pm deadline", "18:00")
    assert not evaluate.mentions_time("back around 16:20", "18:00")


def test_numbers_from_the_question_itself_are_not_invented():
    why = "Under your 7 hours and close to the 1200 m you asked for."
    _, wrong = evaluate.check_facts(
        why, ROUTE, travel_min=None, question="At most 7 hours, about 1200 m up."
    )
    assert wrong == []
