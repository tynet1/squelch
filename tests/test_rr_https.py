"""The RadioReference API carries the account password, so it must be HTTPS."""
from pathlib import Path

import pytest

from server import rr

WSDL = Path(__file__).parent / "data" / "rr_min.wsdl"


def test_default_wsdl_is_https():
    assert rr.WSDL_URL.startswith("https://")


def test_plain_http_wsdl_is_refused():
    with pytest.raises(rr.RRError):
        rr.RRClient("http://api.radioreference.com/soap2/?wsdl")


def test_http_endpoint_in_wsdl_is_upgraded():
    from zeep import Client
    client = Client(str(WSDL))
    # zeep's own default proxy would post to the http:// address in the WSDL...
    assert client.service._binding_options["address"].startswith("http://")
    # ...ours never does.
    svc = rr._https_service(client)
    assert svc._binding_options["address"] == "https://api.radioreference.com/soap2/index.php"


def test_force_https():
    assert rr.force_https("http://x/y") == "https://x/y"
    assert rr.force_https("https://x/y") == "https://x/y"
