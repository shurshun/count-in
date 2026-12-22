from http.client import HTTPConnection

from countin import remote, projects
from countin.core import songs


def test_remote():
    session = remote.Session("127.0.0.1")
    def post(key, path="/next", origin=None):
        c = HTTPConnection(*session.server_address,timeout=3)
        c.request("POST",path,headers={"X-Count-In":key, "Origin":origin or session.url})
        reply = c.getresponse()
        reply.read()
        c.close()
        return reply.status
    try:
        assert post("invalid")==403
        assert post(session.code,origin="https://example.org")==403
        assert post(session.code,"/files")==404
        assert session.actions.empty()
        assert post(session.code)==200
        assert session.actions.get_nowait()[1]=="next"
    finally:
        session.close()


def test_sync_without_overwriting(tmp_path, monkeypatch):
    monkeypatch.setattr(songs,"folder",lambda: tmp_path/"songs")
    k = "a"*32
    songs.save(k,dict(t0=0,bpm=120))
    folder = tmp_path/"group"
    assert projects.exchange(k,folder,dict(t0=1,bpm=111))==0
    assert projects.exchange(k,folder)==1
    assert projects.exchange(k,folder)==0
    assert songs.load(k)["bpm"]==120
