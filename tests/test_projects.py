import json
from types import SimpleNamespace

import pytest

from countin import projects
from countin.core import songs


def test_queries():
    song = dict(bpm=131.5, key="Dm", folder="Band", tags="fast, Riff", tuning="Drop D", copies=["copy"])
    assert projects.matches(song, dict(low=130, high=132, tags="riff", tuning="drop D", folder="band", key="dm", duplicates=True))
    assert projects.matches(song, dict(tags="riff, FAST"))
    assert not projects.matches(song, dict(tags="riff, missing"))
    for q in (dict(high=131), dict(tags="ri"), dict(key="D"), dict(tuning="E")):
        assert not projects.matches(song, q)


def test_portable(tmp_path, monkeypatch):
    monkeypatch.setattr(songs, "folder", lambda: tmp_path/"settings")
    src = tmp_path/"track.wav"
    src.write_bytes(b"song")
    dest = tmp_path/"other"
    dest.mkdir()
    k = songs.key(src)
    songs.save(k, {"bpm": 120})
    path = tmp_path/"demo.countin"
    projects.pack(path, SimpleNamespace(key=k, path=src), {"tags": "rock"})
    songs.save(k, {"bpm": 100})
    copy, info = projects.unpack(path, dest, {".wav"})
    assert copy.read_bytes() == src.read_bytes() and info["tags"] == "rock"
    assert songs.load(k) == {"bpm": 100}
    v = next((songs.folder()/"versions"/k).glob("*.json"))
    assert json.loads(v.read_text())["state"]["bpm"] == 120
    copy.write_bytes(b"different")
    with pytest.raises(FileExistsError):
        projects.unpack(path, dest, {".wav"})
    assert copy.read_bytes() == b"different"
