import pytest
from leadradar_core.modules.leads.router import csv_text


@pytest.mark.parametrize("value", ["=HYPERLINK(1)", "+1", "-2+3", "@SUM(A1)", "\tx", "\rx"])
def test_formula_like_cells_are_neutralised(value: str) -> None:
    assert csv_text(value) == f"'{value}"


@pytest.mark.parametrize("value", ["Acme GmbH", "acme.com", "A = B", "3M", ""])
def test_ordinary_text_is_untouched(value: str) -> None:
    assert csv_text(value) == value


def test_none_is_an_empty_cell() -> None:
    assert csv_text(None) == ""
