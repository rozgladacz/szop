import pytest

from app.services import costs
from app.services.costs.role_totals import ModelCost, price_cost_group


@pytest.mark.parametrize("traits,expected", [
    (["Skok", "Szybki"], 20),
    (["Skok", "Szybki", "Zwinny"], 22.5),
    (["Samolot", "Skok", "Zwinny"], 40),
    (["Samolot", "Szybki"], 45),
])
def test_transport_mobility(traits, expected):
    assert costs.ability_cost_from_name("Transport", "10", traits) == expected
    assert costs.passive_cost("Szybki", 2) == 3


@pytest.mark.parametrize("together,expected", [(True, 19.8), (False, 19)])
def test_shared_special_peak(together, expected):
    rows = [ModelCost((0, 0, 0, 10, 8 if together else 0), 5, 1),
            ModelCost((0, 0, 0, 0, 0 if together else 8), 5, 1)]
    role, members = price_cost_group([[rows[0]], [rows[1]]], None)
    assert sum(m.total(role) for m in members) == pytest.approx(expected)
