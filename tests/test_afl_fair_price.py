"""AFL Betting Edges: the bookie's cut comes out before a price is called an edge (24 Dec 2026)."""
from collections import defaultdict

import pytest

from afl_routes import fair_win_chance


def _rows(market, prices, line=None):
    """prices: {bookie: (first side, other side)}. Returns the first side's rows and the lookup."""
    ours, by_book = [], defaultdict(list)
    names = ('Over', 'Under') if market == 'totals' else ('Carlton', 'Geelong')
    for book, pair in prices.items():
        for i, odds in enumerate(pair):
            if odds is None:
                continue
            row = {'event_id': 'e', 'market': market, 'bookmaker': book, 'selection_name': names[i], 'odds': odds,
                   'line': -line if i and market == 'spreads' and line is not None else line}
            by_book[('e', market, book)].append(row)
            if i == 0:
                ours.append(row)
    return ours, by_book


def test_two_dollars_against_a_one_ninety_market_is_break_even_not_an_edge():
    chance, books = fair_win_chance(*_rows('h2h', {b: (1.90, 1.90) for b in 'abc'}))
    assert books == 3 and chance == pytest.approx(0.5)
    assert (chance - 1 / 2.00) * 100 == pytest.approx(0)          # used to show 2.6%


@pytest.mark.parametrize('market,line', [('h2h', None), ('spreads', -10.5), ('spreads', 0.0), ('totals', 165.5)])
def test_each_market_finds_its_other_side(market, line):
    chance, _ = fair_win_chance(*_rows(market, {'a': (1.60, 2.40), 'b': (1.60, 2.40)}, line))
    assert chance == pytest.approx(0.6)


def test_a_bookie_with_no_other_side_or_another_line_is_skipped():
    ours, by_book = _rows('spreads', {'a': (1.9, 1.9), 'b': (1.9, None)}, -10.5)
    by_book[('e', 'spreads', 'b')].append({'selection_name': 'Geelong', 'line': 14.5, 'odds': 2.1})
    assert fair_win_chance(ours, by_book) is None                 # one usable bookie is not a market
