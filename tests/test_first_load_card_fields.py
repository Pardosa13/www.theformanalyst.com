"""Barriers and speed map positions must show from the first load, not only after a re-score."""
import inspect
from types import SimpleNamespace

import app as appmod
import chat_assistant


def test_barrier_is_read_from_the_puntingform_column():
    assert appmod._barrier_number({'horse barrier': '7'}) == 7
    assert appmod._barrier_number({'barrier': '4'}) == 4
    assert appmod._barrier_number({'horse barrier': ''}) is None
    assert appmod._barrier_number({'horse barrier': 'x'}) is None
    assert '_barrier_number(horse_data)' in inspect.getsource(appmod.process_and_store_results)


def test_speed_map_is_read_under_either_spelling():
    for key in ('runningposition', 'runningPosition'):
        horse = SimpleNamespace(csv_data={key: 'leader'}, form='', prediction=None)
        assert chat_assistant.runner_form(horse)['speed_map'] == 'LEADER'
    assert chat_assistant.runner_form(SimpleNamespace(csv_data={}, form='', prediction=None))['speed_map'] is None
