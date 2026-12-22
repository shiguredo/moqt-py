"""moqt.moq.Client の接続方式選択の単体テスト。"""

import pytest
from moqt import moqt
from moqt.moq import Client, Transport
from moqt.moq._io import ClientTransport, _alpn_protocols
from moqt.moq._runtime import MOQTError
from moqt.moq.transport import MOQT_PROTOCOL


def test_url_scheme_must_be_moqt() -> None:
    """
    `moqt://` 以外の URL を拒否することを確認する。

    MOQT の URI は `moqt://` である
    (draft-ietf-moq-transport-23 §6.1 (MOQT URI Scheme))。
    """
    with pytest.raises(ValueError, match="use moqt://"):
        Client(url="https://127.0.0.1:4433/webtransport")


@pytest.mark.parametrize(
    ("url", "expected_error"),
    [
        ("moqt://example.com/live%2", "not a valid RFC 3986 path or query"),
        ("moqt://example.com/live?source=%ZZ", "not a valid RFC 3986 path or query"),
        ("moqt://example%ZZ.com/live", "not a valid RFC 3986 authority"),
        ("moqt://user@example.com/live", "userinfo is not supported"),
    ],
    ids=["path", "query", "authority", "userinfo"],
)
def test_client_rejects_an_invalid_connection_uri(url: str, expected_error: str) -> None:
    """
    接続を始める前の Client の構築時に、不正な接続先 URI を拒否することを確認する。

    moqt-rs の d958613 は RFC 3986 §2.1 (Percent-Encoding) に従わない値を URI の
    解析時に拒否する。同 §3.2.1 (User Information) が許すとおり、userinfo も
    拒否する。MOQT URI の構文は draft-ietf-moq-transport-23 §6.1 で定義され、
    将来の draft 改版で変わる可能性がある。
    """
    with pytest.raises(ValueError, match=expected_error):
        Client(url=url)


def test_client_rejects_a_url_longer_than_the_limit() -> None:
    """
    接続先 URL が上限 (8,192 バイト) を超える場合は構築時に拒否することを確認する。

    moqt-rs の `MAX_MOQT_URL_LENGTH` は GOAWAY の New Session URI の上限と同じ値であり、
    長大な URL で authority / path / fragment の分解に時間とメモリを使わないよう
    解析の先頭で長さを検証する
    (draft-ietf-moq-transport-23 §9.2 (GOAWAY) / §6.1 (MOQT URI Scheme))。
    """
    prefix = "moqt://example.com/"
    max_url = prefix + "a" * (8192 - len(prefix))

    # 上限ちょうどの URL は受理される
    assert Client(url=max_url).transport is Transport.WebTransportOverHTTP3
    # 上限を 1 バイト超える URL は実値を出さずに長さ超過として拒否される
    with pytest.raises(ValueError, match="URL is too long"):
        Client(url=max_url + "a")


def test_default_transport_is_webtransport_over_http3() -> None:
    """
    `transport` を省略した場合に WT-H3 になり、https URI へ接続することを確認する。

    WebTransport では moqt URI のスキームを https に置き換えた URI へ
    extended CONNECT を送る (draft-ietf-moq-transport-23 §6.2.1 (WebTransport))。
    """
    client = Client(url="moqt://127.0.0.1:4433/webtransport")
    assert client.transport is Transport.WebTransportOverHTTP3
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    assert transport.transport is Transport.WebTransportOverHTTP3
    assert transport.url == "https://127.0.0.1:4433/webtransport"
    # ALPN は HTTP/3 を使う
    assert _alpn_protocols(transport.transport) == [b"h3"]


def test_webtransport_over_http2_uses_the_https_uri() -> None:
    """
    WT-H2 が https URI へ接続することを確認する。
    """
    client = Client(
        url="moqt://127.0.0.1:4433/webtransport",
        transport=Transport.WebTransportOverHTTP2,
    )
    assert client.transport is Transport.WebTransportOverHTTP2
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    assert transport.transport is Transport.WebTransportOverHTTP2
    assert transport.url == "https://127.0.0.1:4433/webtransport"
    assert _alpn_protocols(transport.transport) == [b"h2"]


@pytest.mark.parametrize(
    "transport_kind",
    [Transport.WebTransportOverHTTP2, Transport.WebTransportOverHTTP3],
    ids=["wt-h2", "wt-h3"],
)
def test_webtransport_sends_stop_sending_from_the_unified_client(
    transport_kind: Transport,
) -> None:
    """
    WebTransport の STOP_SENDING が統一したトランスポート API から送られることを確認する。

    状態機械が cancel で要求するのは STOP_SENDING であり、RESET_STREAM は
    ストリームの破棄である
    (draft-ietf-moq-transport-23 §6.4.2.3 (Request Cancellation and Rejection) /
    §12.2 (Session Termination Codes))。Rust の I/O 層は HTTP/2 / HTTP/3 の
    どちらでも STOP_SENDING を送出するため、moqt-py は接続方式で分けない。
    """
    client = Client(url="moqt://127.0.0.1:4433/webtransport", transport=transport_kind)
    transport = client._transport
    assert isinstance(transport, ClientTransport)

    # 状態機械の STOP_SENDING は STOP_SENDING の送出口へ繋がる
    ops = client._transport_ops()
    assert ops.stop_sending == transport.stop_sending
    # reset による代替ではない
    assert ops.stop_sending != transport.reset_stream


def test_webtransport_over_http2_accepts_ca_file() -> None:
    """
    WT-H2 でも `ca_file` を指定できることを確認する。

    TLS の設定は Rust 側の I/O 層が行うため、HTTP/2 でも CA 証明書を指定できる。
    """
    client = Client(
        url="moqt://127.0.0.1:4433/webtransport",
        transport=Transport.WebTransportOverHTTP2,
        ca_file="ca.pem",
    )
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    assert transport._ca_file == "ca.pem"


def test_quic_connects_to_the_uri_authority() -> None:
    """
    QUIC 直接接続が URI の authority へ接続することを確認する。

    authority の host と port (省略時は 443) へ QUIC 接続する
    (draft-ietf-moq-transport-23 §6.2.2 (Native QUIC))。
    """
    client = Client(url="moqt://example.com:4433/live", transport=Transport.Quic)
    assert client.transport is Transport.Quic
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    assert (transport._host, transport._port) == ("example.com", 4433)

    # port を省略した場合は 443 になる (§6.2 (Session establishment))
    default_port = Client(url="moqt://example.com", transport=Transport.Quic)
    default_transport = default_port._transport
    assert isinstance(default_transport, ClientTransport)
    assert default_transport._port == 443


def test_quic_sets_authority_and_path_setup_options() -> None:
    """
    QUIC 直接接続で AUTHORITY と PATH が SETUP に載ることを確認する。

    authority、path-abempty、query を Setup Option で通知しなければならない。
    path には query を `?` で連結し、path が無い場合は `/` にする
    (draft-ietf-moq-transport-23 §6.2.2 (Native QUIC) / §9.1.1 (AUTHORITY) /
    §9.1.2 (PATH))。
    """
    # 有効な percent-encoding はデコードせず、そのまま wire に載せる。
    # fragment は接続先の一部ではないため無視する (§6.1.1 (Fragment Identifiers))。
    client = Client(
        url="moqt://example.com:4433/live%20feed?source=%23#ignored",
        transport=Transport.Quic,
    )
    assert client._setup_options == {
        moqt.SETUP_OPTION_AUTHORITY: b"example.com:4433",
        moqt.SETUP_OPTION_PATH: b"/live%20feed?source=%23",
    }

    # path を省略した場合は `/` になる
    default_path = Client(url="moqt://example.com:4433", transport=Transport.Quic)
    assert default_path._setup_options == {
        moqt.SETUP_OPTION_AUTHORITY: b"example.com:4433",
        moqt.SETUP_OPTION_PATH: b"/",
    }


def test_qmux_connects_to_the_uri_authority() -> None:
    """
    QMux 接続が URI の authority へ接続することを確認する。

    authority の host と port (省略時は 443) へ TCP 接続し、TLS では MOQT の ALPN を
    提示する (draft-nandakumar-moq-qmux-moqt-00 §3.2 (ALPN Identification))。
    """
    client = Client(url="moqt://example.com:4433/live", transport=Transport.Qmux)
    assert client.transport is Transport.Qmux
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    assert (transport._host, transport._port) == ("example.com", 4433)

    # port を省略した場合は 443 になる (§6.2 (Session establishment))
    default_port = Client(url="moqt://example.com", transport=Transport.Qmux)
    default_transport = default_port._transport
    assert isinstance(default_transport, ClientTransport)
    assert default_transport._port == 443


def test_qmux_offers_the_moqt_alpn_protocol() -> None:
    """
    QMux over TLS が MOQT の ALPN を提示することを確認する。

    QMux を TLS で使う場合は ALPN が必須であり、MOQT over QMux は native QUIC と
    同じ値を使う (draft-ietf-quic-qmux-02 §8.1 (Protocol Negotiation) /
    draft-nandakumar-moq-qmux-moqt-00 §3.2 (ALPN Identification))。
    """
    client = Client(
        url="moqt://example.com:4433/live",
        transport=Transport.Qmux,
        verify_peer=False,
    )
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    assert _alpn_protocols(transport.transport) == [MOQT_PROTOCOL.encode()]
    # 証明書の検証を無効にする指定は I/O 層へ渡す
    assert transport._verify_peer is False


def test_qmux_sets_authority_and_path_setup_options() -> None:
    """
    QMux でも AUTHORITY と PATH が SETUP に載ることを確認する。

    QMux は WebTransport ではないため、HTTP 層が URI を運ぶことはない。そのため
    native QUIC と同じく Setup Option で通知する
    (draft-ietf-moq-transport-23 §6.2.2 (Native QUIC) / §9.1.1 (AUTHORITY) /
    §9.1.2 (PATH))。
    """
    client = Client(url="moqt://example.com:4433/live?token=1", transport=Transport.Qmux)
    assert client._setup_options == {
        moqt.SETUP_OPTION_AUTHORITY: b"example.com:4433",
        moqt.SETUP_OPTION_PATH: b"/live?token=1",
    }


def test_webtransport_rejects_authority_and_path_setup_options() -> None:
    """
    WebTransport では AUTHORITY と PATH を拒否することを確認する。

    どちらも WebTransport では送ってはならない
    (draft-ietf-moq-transport-23 §9.1.1 (AUTHORITY) / §9.1.2 (PATH))。
    """
    with pytest.raises(ValueError, match="only valid for QUIC and QMux connections"):
        Client(
            url="moqt://127.0.0.1:4433/webtransport",
            setup_options={moqt.SETUP_OPTION_PATH: b"/live"},
        )


def test_qmux_wires_stream_reset_and_stop_sending() -> None:
    """
    QMux の reset / STOP_SENDING が送出 API へ配線されていることを確認する。

    QMux は RESET_STREAM と STOP_SENDING を QUIC のフレームとして扱う。配線が
    外れると `MOQTError` を送出する実装へ戻るため、同一の関数であることを確認する。
    """
    client = Client(url="moqt://example.com:4433/live", transport=Transport.Qmux)
    transport = client._transport
    assert isinstance(transport, ClientTransport)
    ops = client._transport_ops()
    assert ops.reset_stream == transport.reset_stream
    assert ops.stop_sending == transport.stop_sending


async def test_qmux_reports_unsupported_datagram() -> None:
    """
    QMux が対応していないデータグラムが理由の分かるエラーになることを確認する。

    QMux はデータグラムを規定しているが、現状の MOQT 経路では送らない
    (draft-ietf-quic-qmux-02 §9.1 (Unreliable Datagram Extension))。黙って捨てずに
    状態機械から呼ばれた時点で失敗させる。
    """
    client = Client(url="moqt://example.com:4433/live", transport=Transport.Qmux)
    ops = client._transport_ops()
    with pytest.raises(MOQTError, match="does not support datagrams"):
        await ops.send_datagram(b"datagram")
