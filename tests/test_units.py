"""Radio unit names: stored, shown in status, handed to OP25."""
import importlib

from fastapi.testclient import TestClient

from server import op25_config
from server.store import Store


def test_store(tmp_path):
    s = Store(tmp_path / "squelch.db")
    s.set_unit(1234, "Engine 214")
    s.set_unit(1234, "Engine 215")
    s.set_unit(99, "Chief")
    assert s.unit_tags() == {99: "Chief", 1234: "Engine 215"}
    s.set_unit(99, "")
    assert s.unit_tags() == {1234: "Engine 215"}


def test_trunk_picks_up_units_file(tmp_path):
    trunk = tmp_path / "trunk.tsv"
    trunk.write_text('"Sysname"\t"Control Channel List"\n"X"\t"851.0125"\n')
    assert op25_config.load_trunk(trunk)["rid_tags_file"] == ""
    (tmp_path / "squelch_units.tsv").write_text("1234\tEngine 214\n")
    system = op25_config.load_trunk(trunk)
    assert system["rid_tags_file"].endswith("squelch_units.tsv")
    cfg = op25_config.build_op25_config(system, op25_config.normalize_sdr(None))
    assert cfg["trunking"]["chans"][0]["rid_tags_file"] == system["rid_tags_file"]


def test_api_and_status(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    importlib.reload(op25_config)
    import server.main as main
    main = importlib.reload(main)
    try:
        with TestClient(main.app) as c:
            assert c.put("/api/units/1234", json={"tag": "Engine\t214"}).json()["tag"] == "Engine 214"
            assert (tmp_path / "squelch_units.tsv").read_text() == "1234\tEngine 214\n"
            assert c.get("/api/units").json() == [{"rid": 1234, "tag": "Engine 214"}]
            assert c.put("/api/units/0", json={"tag": "x"}).status_code == 400

            async def fake_fetch(client, url, timeout=3.0):
                return "raw"
            monkeypatch.setattr(main.op25_client, "fetch_update", fake_fetch)
            monkeypatch.setattr(main.op25_client, "normalize_update",
                                lambda u: {"tgid": 100, "src_addr": 1234, "src_tag": ""})
            assert c.get("/api/status").json()["src_tag"] == "Engine 214"

            assert c.delete("/api/units/1234").status_code == 200
            assert not (tmp_path / "squelch_units.tsv").exists()
    finally:
        importlib.reload(paths)
        importlib.reload(op25_config)
