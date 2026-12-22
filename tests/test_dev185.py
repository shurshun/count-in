from countin.core.zones import Bar
from countin.midi_out import Sequence


def test_midi_output_seek_and_loop():
    bars = [Bar(2*i, 2*i+2, [2*i+j/2 for j in range(4)]) for i in range(4)]
    seq = Sequence(bars, [(1, 18, 3), (2, -1, 6), (3, 22, 0)], 2, True)
    assert seq.messages(0) == [[193,18],[177,43,3],[242,0,0],[250],[248]]
    packets = [p for i in range(1, 201) for p in seq.messages(i*.01)]
    assert packets.count([248]) == 96
    assert [p for p in packets if p[0]!=248] == [[177,43,6]]
    assert seq.messages(5)[:2] == [[193,22],[177,43,0]]
    assert seq.messages(2)[:2] == [[193,18],[177,43,6]]
    assert seq.messages(2) == []


def test_midi_compound_meter():
    seq = Sequence([Bar(0, 1.5, [0, .75], "6/8")], [], 1, True)
    assert sum(p == [248] for i in range(150) for p in seq.messages(i*.01)) == 72
