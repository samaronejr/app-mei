import json
import sys
from contextlib import closing
from http.client import HTTPConnection


def test_fake_peer_changes_state_only_on_accepted_post() -> None:
    fake = sys.modules["apps.integrations.focus.ciencia_qualification"]
    target, body = "/v2/nfes_recebidas/33" + "0" * 42, b'{"tipo":"ciencia"}'
    post = f"{target}/manifesto"
    with fake._fake_origin(fake.SYNTHETIC_CNPJ) as url:
        posts = [(target, body, 400), (post, b"{}", 400), (post, body, 200)]
        with closing(HTTPConnection(url.removeprefix("http://"), timeout=5)) as peer:
            for path, payload, expected in [(target, None, 200), *posts]:
                if payload is not None:
                    peer.request("POST", path, payload)
                    with peer.getresponse() as reply:
                        assert reply.status == expected, (path, payload)
                peer.request("GET", target)
                with peer.getresponse() as reply:
                    state = json.loads(reply.read())["manifestacao_destinatario"]
                    wanted = "ciencia" if expected == 200 and payload else None
                    assert (reply.status, state) == (200, wanted), (path, payload)
