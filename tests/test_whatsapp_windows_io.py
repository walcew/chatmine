from pathlib import Path

from chatmine.providers.whatsapp._windows import _leveldb_snapshot


def test_leveldb_snapshot_skips_vanished_and_locked_files(tmp_path, monkeypatch):
    """O app compacta enquanto a gente lê: um `.ldb` listado pode ter sumido quando a cópia
    chega nele, e o LOCK não abre. O snapshot pula os dois e copia o resto."""
    src = tmp_path / "idb"
    src.mkdir()
    (src / "000001.log").write_bytes(b"log")
    (src / "000002.ldb").write_bytes(b"ldb")
    (src / "LOCK").write_bytes(b"")  # simula o travado: não dá para ler
    ghost = src / "000003.ldb"  # listado, mas apagado pela compactação

    real_iterdir = Path.iterdir
    real_copyfile = __import__("shutil").copyfile

    def iterdir(self):
        yield from real_iterdir(self)
        if self == src:
            yield ghost

    def copyfile(a, b, *args, **kwargs):
        if Path(a).name == "LOCK":
            raise PermissionError(13, "Permission denied", str(a))
        return real_copyfile(a, b, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr("shutil.copyfile", copyfile)

    with _leveldb_snapshot(src) as snapshot:
        assert snapshot != src
        assert sorted(p.name for p in snapshot.iterdir()) == ["000001.log", "000002.ldb"]
        assert (snapshot / "000002.ldb").read_bytes() == b"ldb"
    assert not snapshot.exists()  # temporário limpo ao sair


def test_cache_roundtrip_and_key_mismatch(tmp_path, monkeypatch):
    from chatmine.providers.whatsapp import _windows as w

    monkeypatch.setattr(w, "_cache_root", lambda: tmp_path)
    cache = w._load_cache("conta|MANIFEST-1")
    assert cache["by_conv"] == {}
    cache["by_conv"]["x@c.us"] = {b"k": (1, {"id": "x"})}
    cache["dirty"] = True
    w._save_cache(cache)

    again = w._load_cache("conta|MANIFEST-1")
    assert again["by_conv"]["x@c.us"][b"k"] == (1, {"id": "x"})
    assert not again.get("dirty")
    assert w._load_cache("outra-conta|MANIFEST-1")["by_conv"] == {}


def test_conv_records_deserializes_only_changed_seqs(monkeypatch):
    from types import SimpleNamespace

    from chatmine.providers.whatsapp import _windows as w

    records = [SimpleNamespace(user_key=b"a", seq=1), SimpleNamespace(user_key=b"b", seq=5)]
    cache = {"by_conv": {"c": {b"a": (1, {"id": "a"}), b"b": (4, {"id": "b-velha"})}}}
    store = w.WindowsStore(db=None, names={}, raw_by_conv={"c": records}, cache=cache)
    calls: list[list[int]] = []

    def fake_deserialize(_store, recs):
        calls.append([r.seq for r in recs])
        return {r.seq: {"id": f"b-{r.seq}"} for r in recs}

    monkeypatch.setattr(w, "_deserialize_records", fake_deserialize)
    values = w._conv_records(store, "c")
    assert calls == [[5]]  # só a linha regravada (seq novo) foi desserializada
    assert sorted(v["id"] for v in values) == ["a", "b-5"]
    assert cache["dirty"] is True
