"""The record beside a UFC pick is the full UFC one, not the few fights our database links."""
import mma_model
import mma_sync


def test_full_record_replaces_the_thin_one():
    live = mma_model.Live.__new__(mma_model.Live)
    rec = mma_model.Record()
    rec.n, rec.wins, rec.losses, rec.results = 5, 3, 1, [1.0, 1.0, 0.0, 0.5, 1.0]
    live.recs = {mma_model._key('Neil Magny'): rec}
    factors = {'Neil Magny': {'wins': 1, 'losses': 0, 'glicko': 1500}, 'New Guy': {'wins': 4, 'losses': 0}}
    mma_sync.show_ufc_records(factors, live, ('Neil Magny', 'New Guy'))
    assert factors['Neil Magny'] == {'wins': 3, 'losses': 1, 'draws': 1, 'recent_form': 'W-D-L-W-W',
                                     'glicko': 1500, 'record_from': 'ufc'}
    assert factors['New Guy']['wins'] == 0 and factors['New Guy']['recent_form'] == 'N/A'
