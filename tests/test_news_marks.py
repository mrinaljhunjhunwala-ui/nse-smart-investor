"""Filing marks on Verdict Calibration read "too early" under 30 marks."""
from analysis.news_rating import MIN_MARKS, mark_grades


def test_marks_wait_for_enough_results():
    rows = [{"rating": "good", "ret_5d": 3.0, "ew_5d": 1.0} for _ in range(MIN_MARKS)]
    rows += [{"rating": "bad", "ret_5d": -3.0, "ew_5d": 1.0}]
    t = mark_grades(rows).set_index("Mark")
    assert t.loc["🟢 good", "5 days later vs average stock"] == "+2.0 points (30 marks)"
    assert t.loc["🟢 good", "20 days later vs average stock"] == "Too early (0 of 30)"
    assert t.loc["🔴 bad", "5 days later vs average stock"] == "Too early (1 of 30)"
    assert mark_grades([]).empty
