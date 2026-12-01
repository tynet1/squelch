import json

import pytest

from server import op25_config as oc

TSV = (
    "Sys Name\tControl Channel List\tOffset\tNAC\tWACN\tSYSID\tSites File\tUnit Id File\tWhitelist\tBlacklist\tCenter Frequency\n"
    "County P25\t851.0125,851.5125\t0\t659\t781824\t419\n"
)


def test_load_trunk(tmp_path):
    p = tmp_path / "trunk.tsv"
    p.write_text(TSV)
    sysd = oc.load_trunk(p)
    assert sysd["name"] == "County P25"
    assert sysd["control_channels"] == ["851.0125", "851.5125"]
    assert sysd["nac"] == "659"


def test_missing_sdr_defaults_to_single(tmp_path):
    cfg = oc.load_sdr(tmp_path / "nope.json")
    assert cfg["mode"] == "single"
    assert cfg["control"]["serial"] == ""


def test_dual_config_pins_control_receiver_first(tmp_path):
    p = tmp_path / "trunk.tsv"
    p.write_text(TSV)
    sdr = oc.normalize_sdr({
        "mode": "dual",
        "control": {"serial": "P25-NOOELEC", "gain": "LNA:40"},
        "voice": {"serial": "P25-VOICE"},
    })
    cfg = oc.build_op25_config(oc.load_trunk(p), sdr)
    json.dumps(cfg)  # serialisable

    assert [d["args"] for d in cfg["devices"]] == ["rtl=P25-NOOELEC", "rtl=P25-VOICE"]
    assert all(d["tunable"] for d in cfg["devices"])
    ch0, ch1 = cfg["channels"]
    assert (ch0["name"], ch0["device"], ch0["squelch_role"]) == ("Control", "sdr_control", "control")
    assert (ch1["name"], ch1["device"], ch1["squelch_role"]) == ("Voice", "sdr_voice", "voice")
    assert ch0["trunking_sysname"] == ch1["trunking_sysname"] == "County P25"

    tk = cfg["trunking"]
    assert tk["module"] == "squelch_tk_p25.py"
    assert tk["chans"][0]["sysname"] == "County P25"
    assert tk["chans"][0]["control_channel_list"] == "851.0125,851.5125"
    assert cfg["terminal"]["terminal_type"] == "http:127.0.0.1:8080"


def test_single_config_has_one_unpinned_receiver(tmp_path):
    p = tmp_path / "trunk.tsv"
    p.write_text(TSV)
    cfg = oc.build_op25_config(oc.load_trunk(p), oc.normalize_sdr({"mode": "single"}))
    assert len(cfg["channels"]) == 1 and len(cfg["devices"]) == 1
    assert "squelch_role" not in cfg["channels"][0]
    assert cfg["devices"][0]["args"] == "rtl=0"


@pytest.mark.parametrize("bad", [
    {"mode": "dual", "control": {"serial": "A"}, "voice": {"serial": "A"}},
    {"mode": "triple"},
    {"control": {"serial": "a,b"}},
    {"control": {"ppm": "x"}},
])
def test_invalid_sdr_rejected(bad):
    with pytest.raises(oc.ConfigError):
        oc.normalize_sdr(bad)


def test_owned_serials(tmp_path):
    p = tmp_path / "sdr.json"
    oc.save_sdr({"mode": "single", "control": {"serial": "C"}, "voice": {"serial": "V"}}, p)
    assert oc.owned_serials(p) == ["C"]
    oc.save_sdr({"mode": "dual", "control": {"serial": "C"}, "voice": {"serial": "V"}}, p)
    assert oc.owned_serials(p) == ["C", "V"]


def test_nac_literal_sanitised():
    assert oc._as_literal("0x293") == "0x293"
    assert oc._as_literal("659") == "659"
    assert oc._as_literal("__import__('os')") == "0"


def test_load_trunk_quoted_store_format(tmp_path):
    # Format written by server.main.write_op25_config from a saved system/site
    p = tmp_path / "trunk.tsv"
    p.write_text(
        '"Sysname"\t"Control Channel List"\t"Offset"\t"NAC"\t"Modulation"\t"TGID Tags File"\t"Whitelist"\t"Blacklist"\t"Center Frequency"\n'
        '"Metro P25"\t"851.0125,852.5"\t"0"\t"0x293"\t"c4fm"\t"squelch_tags.tsv"\t""\t"squelch_blacklist.tsv"\t""\n'
    )
    sysd = oc.load_trunk(p)
    assert sysd["name"] == "Metro P25"
    assert sysd["control_channels"] == ["851.0125", "852.5"]
    assert sysd["nac"] == "0x293"
    assert sysd["tgid_tags_file"] == str(tmp_path / "squelch_tags.tsv")
    assert sysd["blacklist"] == str(tmp_path / "squelch_blacklist.tsv")
    cfg = oc.build_op25_config(sysd, oc.normalize_sdr({"mode": "dual", "control": {"serial": "C"}, "voice": {"serial": "V"}}))
    assert {c["demod_type"] for c in cfg["channels"]} == {"fsk4"}
    chan = cfg["trunking"]["chans"][0]
    assert chan["tgid_tags_file"].endswith("squelch_tags.tsv")
    assert chan["blacklist"].endswith("squelch_blacklist.tsv")


def test_load_trunk_falls_back_to_squelch_blacklist(tmp_path):
    p = tmp_path / "trunk.tsv"
    p.write_text(TSV)
    assert oc.load_trunk(p)["blacklist"] == ""
    (tmp_path / oc.BLACKLIST_TSV).write_text("100\n")
    assert oc.load_trunk(p)["blacklist"] == str((tmp_path / oc.BLACKLIST_TSV).resolve())
