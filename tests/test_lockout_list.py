"""Lockout list → OP25 blacklist file (review round 3, item 3)."""
def test_lockout_list_written_to_op25_blacklist(tmp_path, monkeypatch):
    """The Lockout list goes into squelch_blacklist.tsv, so OP25's reload
    (and a restart) see exactly what's locked out now."""
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SQUELCH_CONFIG_DIR", str(tmp_path))
    import server.paths as paths
    importlib.reload(paths)
    import server.main as main
    main = importlib.reload(main)
    sent = []

    async def fake_command(client, command, arg1=0):
        sent.append(command)
    monkeypatch.setattr(main, "_op25_command", fake_command)
    bl = tmp_path / "squelch_blacklist.tsv"
    try:
        with TestClient(main.app) as c:
            c.put("/api/lists/lockout/100", json={"tag": "A"})
            c.put("/api/lists/lockout/200", json={"tag": "B"})
            assert bl.read_text() == "100\n200\n"
            c.delete("/api/lists/lockout/100")
            assert bl.read_text() == "200\n"
            assert sent[-1] == "reload"
            c.delete("/api/lists/lockout")
            assert bl.read_text() == ""
    finally:
        importlib.reload(paths)
