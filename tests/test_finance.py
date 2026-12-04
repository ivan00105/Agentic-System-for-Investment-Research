from decimal import Decimal
from datetime import date, timedelta

import pytest

from research_assistant.finance import fundamentals, quant, risk


def test_ratio_guards_zero_and_negative_denominators():
    assert fundamentals.ratio(Decimal(1), Decimal(4)).value == Decimal("0.25")
    for denominator in (Decimal(0), Decimal(-5)):
        outcome = fundamentals.ratio(Decimal(1), denominator)
        assert outcome.value is None and "zero or negative" in outcome.reason


def test_growth_and_its_negative_base():
    assert fundamentals.growth(Decimal(120), Decimal(100)).value == Decimal("0.2")
    assert fundamentals.growth(Decimal(5), Decimal(-10)).value is None


def test_margin_change_is_in_percentage_points():
    assert fundamentals.change_pp(Decimal("0.12"), Decimal("0.10")).value == Decimal("2.00")


def test_cagr():
    assert fundamentals.cagr(Decimal(100), Decimal(121), Decimal(2)).value == pytest.approx(Decimal("0.1"))
    assert fundamentals.cagr(Decimal(-1), Decimal(121), Decimal(2)).value is None


def test_free_cash_flow_treats_capex_as_spent_whatever_its_sign():
    assert fundamentals.free_cash_flow(Decimal(100), Decimal(30)).value == Decimal(70)
    negative = fundamentals.free_cash_flow(Decimal(100), Decimal(-30))
    assert negative.value == Decimal(70) and "negative" in negative.note


def test_pe_not_meaningful_with_losses():
    assert fundamentals.multiple(Decimal(1000), Decimal(-1), "PE").value is None


def test_risk_measures():
    closes = [100.0, 110.0, 99.0, 108.9]
    assert risk.total_return(closes).value == pytest.approx(0.089)
    assert risk.max_drawdown(closes).value == pytest.approx(-0.1)
    assert risk.volatility(closes, 252).value > 0
    assert risk.volatility(closes[:2], 252).value is None


def test_beta_of_a_stock_moving_twice_the_benchmark():
    bench = {"d1": 100.0, "d2": 101.0, "d3": 100.0, "d4": 102.0}
    stock = {"d0": 50.0, "d1": 100.0, "d2": 102.0, "d3": 99.980198, "d4": 103.979406}
    outcome = risk.beta(stock, bench)
    assert outcome.value == pytest.approx(2.0, rel=1e-3) and "4 shared trading days" in outcome.note


def test_risk_forecast_uses_forward_returns_and_requires_enough_history():
    stock = [100 + index * 0.2 for index in range(80)]
    benchmark = [100 + index * 0.1 for index in range(80)]
    result = risk.forecast(
        stock, benchmark, 5, periods_per_year=252, quantile_low=0.1, quantile_high=0.9,
        trailing_threshold=-0.1, har_week_days=5, har_month_days=22, conformal_coverage=0.8,
        conformal_learning_rate=0.01, min_observations=60,
    )
    assert result.value.observations == 75
    assert result.value.own_low < result.value.own_high
    assert result.value.trail_probability == 0
    assert result.value.own_conformal_scale > 0
    # SPY never fell 10% in 5 sessions here, so there is no selloff figure rather than a relabelled ordinary one.
    assert result.value.worst_selloff_relative_return is None

    insufficient = risk.forecast(
        stock[:20], benchmark[:20], 5, periods_per_year=252, quantile_low=0.1, quantile_high=0.9,
        trailing_threshold=-0.1, har_week_days=5, har_month_days=22, conformal_coverage=0.8,
        conformal_learning_rate=0.01, min_observations=60,
    )
    assert insufficient.value is None and "60" in insufficient.reason


def test_walk_forward_coverage_only_scores_years_after_training_history():
    dates = [(date(2018, 1, 1) + timedelta(days=index)).isoformat() for index in range(1500)]
    stock = [100.0 + index * 0.02 for index in range(len(dates))]
    benchmark = [100.0 + index * 0.01 for index in range(len(dates))]
    result = risk.walk_forward_coverage(
        dates, stock, benchmark, 5, quantile_low=0.1, quantile_high=0.9,
        conformal_coverage=0.8, conformal_learning_rate=0.01,
        min_training_observations=60,
    )
    assert result.value.observations > 0
    assert set(result.value.by_year) == {"2019", "2020", "2021", "2022"}
    assert 0 <= result.value.coverage <= 1
    assert result.value.interval_score >= 0


def test_walk_forward_counts_each_window_once_in_the_year_it_starts():
    dates = [(date(2018, 1, 1) + timedelta(days=index)).isoformat() for index in range(1500)]
    stock = [100.0 + index * 0.02 for index in range(len(dates))]
    result = risk.walk_forward_coverage(
        dates, stock, stock, 5, quantile_low=0.1, quantile_high=0.9,
        conformal_coverage=0.8, conformal_learning_rate=0.01, min_training_observations=60,
    )
    sessions = {year: sum(day[:4] == year for day in dates) for year in result.value.by_year}
    for year, (count, covered, rate) in result.value.by_year.items():
        # The last 5 sessions have no outcome yet, so only the final year can fall short.
        assert count == sessions[year] - (5 if year == "2022" else 0)
        assert rate == pytest.approx(covered / count)
    assert result.value.observations == sum(count for count, _, _ in result.value.by_year.values())


def test_walk_forward_interval_score_uses_the_miss_rate_not_the_range_width():
    dates = [(date(2018, 1, 1) + timedelta(days=index)).isoformat() for index in range(1500)]
    jump = dates.index("2021-06-01")
    # Flat prices give a zero-width interval, so each of the 5 windows holding the jump is one miss.
    stock = [100.0 if index < jump else 110.0 for index in range(len(dates))]
    result = risk.walk_forward_coverage(
        dates, stock, stock, 5, quantile_low=0.1, quantile_high=0.9,
        conformal_coverage=0.8, conformal_learning_rate=0.01, min_training_observations=60,
    )
    misses = result.value.by_year["2021"]
    assert misses[0] - misses[1] == 5
    # 80% range -> alpha 0.2 -> penalty 2 / 0.2 = 10 per unit of return missed (0.1 here).
    assert result.value.interval_score == pytest.approx(5 * 10 * 0.1 / result.value.observations)


@pytest.mark.parametrize("indicators,target,expected", [
    ([True] * 8 + [False] * 2, 0.8, 0.8),
    ([True] * 5 + [False] * 5, 0.8, 0.5),
    ([True, False, True, False, True, False], 0.8, 0.5),
])
def test_kupiec_and_christoffersen_walk_forward_coverage(indicators, target, expected):
    result = risk.coverage_tests(indicators, target)
    assert result.value is not None
    assert result.value.observations == len(indicators)
    assert result.value.hit_rate == pytest.approx(expected)
    assert result.value.kupiec_lr >= 0
    assert 0 <= result.value.kupiec_p_value <= 1
    assert result.value.christoffersen_lr >= 0
    assert 0 <= result.value.christoffersen_p_value <= 1


def test_vix_split_is_clearly_unavailable():
    result = risk.vix_split_unavailable()
    assert result.value is None
    assert "VIX" in result.reason


def test_earnings_window_widens_intervals_by_historical_jump():
    dates = [f"2020-01-{index + 1:02d}" for index in range(10)]
    # Results filed on 2020-01-02 after the close: the stock moves the next day.
    stock = [100.0, 100.0, 110.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    benchmark = [100.0] * len(stock)
    common = dict(
        periods_per_year=252, quantile_low=0.1, quantile_high=0.9, trailing_threshold=-0.1,
        har_week_days=2, har_month_days=3, conformal_coverage=0.8,
        conformal_learning_rate=0.01, min_observations=1, session_dates=dates,
        earnings_dates={"2020-01-02"},
    )
    ordinary = risk.forecast(stock, benchmark, 1, **common)
    adjusted = risk.forecast(stock, benchmark, 1, **common, earnings_in_window=True)
    assert adjusted.value.earnings_jump == pytest.approx(0.1)
    assert adjusted.value.earnings_in_window
    assert adjusted.value.own_high - adjusted.value.own_low > ordinary.value.own_high - ordinary.value.own_low


def test_direction_logistic_is_regularised_and_reports_no_unproven_edge():
    stock = [100.0 + index * 0.25 for index in range(400)]
    benchmark = [100.0 + index * 0.20 for index in range(400)]
    result = quant.direction_forecast(
        stock, benchmark, 20, min_observations=252,
        regularization=0.01, learning_rate=0.05, max_iterations=100,
    )
    assert result.value is not None
    assert 0 <= result.value.probability <= 1
    assert result.value.observations >= 252
    assert isinstance(result.value.reliable_edge, bool)


def test_direction_forecast_uses_the_latest_close():
    stock = [100.0 + (index - 170) ** 2 / 300 for index in range(200)]
    benchmark = [100.0] * len(stock)
    kwargs = dict(min_observations=60, regularization=0.01, learning_rate=0.05, max_iterations=100)

    ordinary = quant.direction_forecast(stock, benchmark, 20, **kwargs).value
    higher_close = quant.direction_forecast(stock[:-1] + [stock[-1] + 10], benchmark, 20, **kwargs).value

    assert ordinary.base_rate == higher_close.base_rate
    assert higher_close.probability != pytest.approx(ordinary.probability)


def test_factor_exposure_and_shortlist_are_pure():
    stock = [0.01, -0.02, 0.03, 0.01, -0.01]
    factors = {"MKT": [0.02, -0.01, 0.02, 0.01, -0.02],
               "SMB": [0.01, 0.01, -0.01, 0.02, 0.01]}
    exposure = quant.factor_exposure(stock, factors, ("MKT", "SMB"))
    assert exposure.value is not None
    assert set(exposure.value.betas) == {"MKT", "SMB"}

    aligned = {
        "A": {f"d{i}": 100 * (1.001 ** i) for i in range(30)},
        "B": {f"d{i}": 100 * (1.002 ** i) for i in range(30)},
    }
    shortlist = quant.shortlist_risk(aligned, None, 252, **SELLOFF)
    assert shortlist.value is not None
    assert shortlist.value.equal_weight_volatility >= 0
    assert len(shortlist.value.correlations) == 1
    assert shortlist.value.selloff_basket_return is None and shortlist.value.selloff_windows == 0


SELLOFF = {"selloff_days": 5, "selloff_drop": -0.10}


def test_shortlist_selloff_is_the_worst_basket_move_while_spy_fell():
    days = [f"d{index:02d}" for index in range(30)]
    # SPY loses 15% across days 10-15 and is flat otherwise.
    benchmark = {day: 100.0 if index < 10 else 85.0 if index >= 15 else 100.0 - (index - 9) * 3 for index, day in enumerate(days)}
    # A holds steady; B loses 30% over the same stretch, so the equal-weight basket loses about 15%.
    steady = {day: 100.0 for day in days}
    falling = {day: 100.0 if index < 10 else 70.0 for index, day in enumerate(days)}
    result = quant.shortlist_risk({"A": steady, "B": falling}, benchmark, 252, **SELLOFF).value
    assert result.selloff_windows >= 1
    assert result.selloff_basket_return == pytest.approx(-0.15, abs=0.03)
    # The old figure was the whole-history drawdown, so it moved with calm periods too; this one must not.
    calm = {day: 100.0 for day in days}
    none = quant.shortlist_risk({"A": steady, "B": falling}, calm, 252, **SELLOFF).value
    assert none.selloff_basket_return is None and none.selloff_windows == 0


def test_strategy_summary_has_drawdown_and_losing_year_count():
    dates = [f"{year}-01-01" for year in range(2018, 2022)]
    returns = [0.1, -0.2, 0.05, 0.08]
    result = quant.strategy_stats("value", dates, returns, 252)
    assert result.value is not None
    assert result.value.worst_drawdown < 0
    assert result.value.losing_years == 1
