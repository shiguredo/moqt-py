"""`moqt.moqt` の codec と sans I/O セッション状態機械のテスト。"""

import pytest
from moqt import _native, moqt
from moqt.moqt import (
    MANDATORY_TRACK_PROPERTY_MIN,
    PADDING_DATAGRAM_TYPE,
    PROP_PRIOR_GROUP_ID_GAP,
    PROP_PRIOR_OBJECT_ID_GAP,
    Event,
    LocationFilter,
    MessageParameters,
    ObjectProperties,
    Session,
    TrackProperties,
    classify_data_stream_type,
    decode_message,
    decode_varint,
    decode_varint_prefix,
    encode_varint,
    is_padding_datagram,
    setup_stream_type,
)

# 実装名がワイヤ長の上限を超えるケースで使う長さ。
# draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure) の値長上限は 2^16-1 である。
IMPLEMENTATION_WIRE_LIMIT = 2**16


def _request_id(event: Event) -> int:
    """イベントの Request ID を取り出す。"""
    assert event.request_id is not None
    return event.request_id


def _message_data(event: Event) -> bytes:
    """イベントのメッセージバイト列を取り出す。"""
    assert event.message_data is not None
    return event.message_data


def _event_data(event: Event) -> bytes:
    """イベントの送信バイト列を取り出す。"""
    assert event.data is not None
    return event.data


def _setup() -> tuple[Session, Session]:
    """SETUP 交換を終えた client / server の組を作る。"""
    client = Session.client("c")
    server = Session.server("s")
    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)
    client.receive_control(server_setup)
    return client, server


def _round_trip(
    client: Session,
    server: Session,
    stream_id: int,
    events: list[Event],
    request_id: int,
) -> list[Event]:
    """request を送り、REQUEST_OK を受け取るまでを往復させる。"""
    client.register_local_request_stream(stream_id, request_id)
    server.receive_request_stream(stream_id, _message_data(events[0]), "peer")
    ok = server.send_request_ok(request_id, {}, {})
    return client.receive_request_stream(stream_id, _message_data(ok[0]), "local")


def _subscribe_round_trip(
    client: Session,
    server: Session,
    stream_id: int,
    track_alias: int = 1,
) -> int:
    """SUBSCRIBE を送り、SUBSCRIBE_OK を受け取るまでを往復させる。"""
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(stream_id, request_id)
    server.receive_request_stream(stream_id, _message_data(events[0]), "peer")
    ok = server.send_subscribe_ok(request_id, track_alias, {}, {})
    client.receive_request_stream(stream_id, _message_data(ok[0]), "local")
    return request_id


def _fetch_round_trip(
    client: Session,
    server: Session,
    stream_id: int,
    parameters: dict[int, object] | None = None,
) -> int:
    """FETCH を送り、FETCH_OK を受け取るまでを往復させる。

    購読と同じ Track への FETCH は、まだ配信実績が無い間は DOES_NOT_EXIST で
    拒否されるため、購読とは別の Track を使う。
    """
    events = client.send_fetch([b"fetch-ns"], b"fetch-track", parameters or {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(stream_id, request_id)
    server.receive_request_stream(stream_id, _message_data(events[0]), "peer")
    ok = server.send_fetch_ok(request_id, {moqt.PARAM_LARGEST_OBJECT: (0, 0)}, {})
    client.receive_request_stream(stream_id, _message_data(ok[0]), "local")
    return request_id


def _terminate_by_goaway_timeout(
    session: Session, request_id: int, request_kind: str
) -> list[Event]:
    """request stream 上の GOAWAY の deadline 満了による終端までを進める。

    draft-ietf-moq-transport-23 §9.2 (GOAWAY) は request stream 上の GOAWAY について
    "SHOULD reset the stream with GOING_AWAY after the indicated timeout" と定める。
    draft-23 では GOAWAY を送れるのは request の receiver だけであるため、呼び出し側は
    SUBSCRIBE / FETCH / TRACK_STATUS の responder (publisher) を渡す。
    deadline は送信時の時刻を基準に決まるため、先に tick で時刻を挿入する。
    `request_kind` は終端通知が運ぶ request 種別であり、その値までここで確認する。
    満了時のイベントを返す。
    """
    session.tick(1000)
    sent = session.send_goaway_on_request_stream(request_id, b"", 100)
    assert [event.kind for event in sent] == ["send_on_stream"]

    events = session.tick(1100)
    terminated = [event for event in events if event.kind == "request_terminated"]
    assert len(terminated) == 1
    assert terminated[0].request_id == request_id
    assert terminated[0].message == {
        "request_kind": request_kind,
        "reason": {"kind": "goaway_timeout"},
    }
    return events


def _object_datagram(
    track_alias: int,
    group_id: int,
    object_id: int,
    payload: bytes,
    publisher_priority: int | None,
    *,
    end_of_group: bool = False,
) -> bytes:
    """OBJECT_DATAGRAM のバイト列を組み立てる。

    Type Flags の並びは Type Flags (vi64)、Track Alias (vi64)、Group ID (vi64)、
    Object ID (vi64)、Publisher Priority (8 bits、省略可能)、Payload である。
    Object ID が 0 の場合は ZERO_OBJECT_ID bit を立てて Object ID を省略し、
    Publisher Priority が `None` の場合は DEFAULT_PRIORITY bit を立てて省略する
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。

    `end_of_group` を真にすると END_OF_GROUP bit を立て、同じ Group ID でこの Object ID
    より大きい Object ID の Object が存在しないことを宣言する (§11.2.1)。
    """
    type_byte = 0x00
    if object_id == 0:
        type_byte |= 0x04
    if publisher_priority is None:
        type_byte |= 0x08
    if end_of_group:
        type_byte |= 0x02
    data = bytearray()
    data += encode_varint(type_byte)
    data += encode_varint(track_alias)
    data += encode_varint(group_id)
    if object_id != 0:
        data += encode_varint(object_id)
    if publisher_priority is not None:
        data.append(publisher_priority)
    data += payload
    return bytes(data)


def test_request_stream_close_is_reported_for_a_local_request() -> None:
    """
    自側が開始した request stream の終端がセッションへ通知されることを確認する。

    状態機械は request を Request ID で識別する。ストリーム ID と Request ID が
    異なる場合でも、終端の通知を未知の Request ID として拒否してはならない。
    """
    client, server = _setup()
    stream_id = 4
    request_id = _subscribe_round_trip(client, server, stream_id)
    assert request_id != stream_id

    # FIN として終端を通知する。未知の Request ID を渡していると PROTOCOL_VIOLATION になる
    client.receive_request_stream_closed(stream_id, False, None)


def test_request_stream_close_is_reported_for_a_peer_request() -> None:
    """
    peer が開始した request stream の終端がセッションへ通知されることを確認する。

    自側が開始していない request でも、最初のメッセージが運んだ Request ID で
    終端を通知しなければならない。
    """
    client, server = _setup()
    stream_id = 4
    _subscribe_round_trip(client, server, stream_id)

    server.receive_request_stream_closed(stream_id, False, None)


def test_request_stream_close_is_ignored_for_an_unknown_stream() -> None:
    """
    自側が把握していない request stream の終端を無視することを確認する。

    状態機械もそのストリームを知らないため、通知してはならない。
    """
    client, _server = _setup()

    client.receive_request_stream_closed(42, False, None)


def test_request_stream_close_is_ignored_after_the_first_notification() -> None:
    """
    同じ request stream の cancel が終端イベントを二重に出さないことを確認する。

    draft-ietf-moq-transport-23 §6.4.2.3 (Request Cancellation and Rejection) の cancel では
    RESET_STREAM と STOP_SENDING が対で届きうる。moqt-rs の d958613 では、終端済みの
    Request ID に対する遅延通知を無視する。Python のストリーム ID による通知でも、
    終端は 1 回だけ観測でき、セッションは維持される。
    """
    client, server = _setup()
    stream_id = 4
    request_id = _subscribe_round_trip(client, server, stream_id)

    # 一度目の cancel だけが購読の終端を通知する。
    events = client.receive_request_stream_closed(stream_id, True, moqt.STREAM_CANCELLED)
    assert [event.kind for event in events] == ["request_terminated"]
    assert events[0].request_id == request_id
    assert client.receive_request_stream_closed(stream_id, True, moqt.STREAM_CANCELLED) == []
    assert client.established is True


def test_peer_reset_without_an_application_error_code_is_not_a_fin() -> None:
    """
    アプリケーションエラーコード無しのリセットを FIN と区別することを確認する。

    draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams) は、WT_APPLICATION_ERROR
    の範囲外のコードで RESET_STREAM を受信した場合に "The WebTransport implementation
    SHOULD deliver this to the application as a stream reset with no application error
    code." と定める。この節番号・規則は draft 由来であり将来 draft 改版で変わる可能性がある。
    moqt-rs はこれを `RequestStreamEnd::Reset` の `error_code` の `None` で表すため、FIN と
    同じ「コード無し」でも終端の種類が異なる。I/O 層が `reset` を渡さないとリセットが FIN
    として扱われ、購読は正常終了として終端してしまう。
    """
    client, server = _setup()
    stream_id = 4
    _subscribe_round_trip(client, server, stream_id)

    # requester (client) がアプリケーションエラーコード無しで cancel する
    events = server.receive_request_stream_closed(stream_id, True, None)

    terminated = [event for event in events if event.kind == "request_terminated"]
    assert len(terminated) == 1
    assert terminated[0].message == {
        "request_kind": "subscribe",
        "reason": {"kind": "peer_stream_reset", "error_code": None},
    }


def test_fin_cannot_carry_an_error_code_or_a_reliable_size() -> None:
    """
    FIN として通知する終端にエラーコードや reliable size を渡せないことを確認する。

    FIN は正常終了でありコードを持たないため、渡された値を黙って捨てると I/O 層の誤りに
    気づけない。とくに「アプリケーションエラーコード無しのリセット」は `reset` が真のときの
    `error_code` の `None` で表すため、`reset` を落としたままコードだけを渡す取り違えを拒否する。
    """
    client, _server = _setup()

    with pytest.raises(ValueError, match="only valid when reset is true"):
        client.receive_control_stream_closed(False, moqt.STREAM_CANCELLED)
    with pytest.raises(ValueError, match="only valid when reset is true"):
        client.receive_request_stream_closed(4, False, None, 4)
    with pytest.raises(ValueError, match="only valid when reset is true"):
        client.receive_data_stream_closed(2, False, None, 4)


def test_responder_fin_asks_the_requester_to_finish_its_direction() -> None:
    """
    responder の FIN を受けた requester に、送信方向を FIN で閉じるよう依頼することを
    確認する。

    draft-ietf-moq-transport-23 §6.4.2.2 (Graceful Request Stream Closure):
    「応答とその後のメッセージを送った後の responder の FIN は request の完了を示し、
    まだ閉じていない requester は自分の方向へ FIN を送る SHOULD がある」。
    SUBSCRIBE では購読を開始した subscriber が requester である
    (同 §3.1 (Subscriptions))。実際に FIN を送るかは I/O 層が判断するため、ここでは
    依頼のイベントだけを確認する。この節番号・規則は draft 由来であり将来 draft 改定で
    変わる可能性がある。
    """
    client, server = _setup()
    stream_id = 4
    _subscribe_round_trip(client, server, stream_id)

    # responder (server) の終端を FIN として通知する
    events = client.receive_request_stream_closed(stream_id, False, None)

    assert [event.kind for event in events] == ["finish_request_stream", "request_terminated"]


def test_requester_fin_does_not_terminate_the_request_at_the_responder() -> None:
    """
    requester の FIN だけでは responder 側の request が終端しないことを確認する。

    draft-ietf-moq-transport-23 §6.4.2.2 (Graceful Request Stream Closure) の FIN は
    方向ごとの終端であり cancel ではない。自側が responder (publisher 役) の場合は
    PUBLISH_DONE を送るまで送信方向が開いており、requester の FIN を受けた時点で
    終端すると必須の応答を送れなくなる。request の終端は、peer の FIN の受信と
    自側が最終メッセージとともに送る FIN の両方が揃った時点で確定する。
    """
    client, server = _setup()
    stream_id = 4
    request_id = _subscribe_round_trip(client, server, stream_id)

    # requester (client) の終端を FIN として通知しても、responder は終端しない
    assert server.receive_request_stream_closed(stream_id, False, None) == []

    # PUBLISH_DONE を FIN とともに送った時点で request が終端する
    events = server.send_publish_done(request_id, moqt.PUBLISH_DONE_TRACK_ENDED, 0, "done")

    assert [event.kind for event in events] == ["send_on_stream", "request_terminated"]
    assert events[0].fin is True


# ─── SETUP と制御ストリーム ─────────────────────────────────


def test_start_emits_control_stream_setup_once() -> None:
    """
    自側制御ストリームが仕様どおりの形式で始まることを確認する。

    control stream の先頭 varint は SETUP メッセージの Type 0x2F00 であり、
    単方向ストリームの種別を兼ねる (draft-ietf-moq-transport-23 §6.4.1 / §9.1)。
    実装名は SETUP の MOQT_IMPLEMENTATION option で通知する。
    """
    implementation = "moqt-py-test"
    session = Session.client(implementation)
    data = session.start()

    # SETUP の Type 0x2F00 は vi64 では 2 バイトになる。ストリーム種別用の
    # 2 個目の 0x2F00 を前置してはならない。
    assert data[:2] == b"\xaf\x00"
    length, length_size = decode_varint(data[2:])
    assert len(data) == 2 + length_size + length

    # draft-ietf-moq-transport-23 §9.1.5 (MOQT IMPLEMENTATION) の option type は
    # 0x07 で、値は長さ付きバイト列として実装名を運ぶ。
    value = implementation.encode()
    assert b"\x07" + encode_varint(len(value)) + value in data[2:]


def test_receive_control_waits_for_the_complete_setup_message() -> None:
    """
    peer 制御ストリームの断片が揃うまで SETUP を処理しないことを確認する。

    WebTransport の受信 fragment 境界は MOQT メッセージ境界と一致しないため、
    途中まで受信した制御メッセージは保持して続きの到着を待つ。
    """
    client = Session.client("moqt-py-test-client")
    server = Session.server("moqt-py-test-server")
    client.start()
    server_setup = server.start()

    # 先頭の 1 バイトは SETUP の Type (0x2F00) の vi64 の途中であり、
    # まだ何も処理できない。
    assert client.receive_control(server_setup[:1]) == []
    assert not client.established

    # 残りをまとめて渡すと SETUP 交換が完了する。
    events = client.receive_control(server_setup[1:])
    assert [event.kind for event in events] == ["established"]
    assert client.established


def test_client_rejects_an_implementation_option_over_the_wire_limit() -> None:
    """
    SETUP option の値長上限を超える実装名を拒否することを確認する。

    draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure) の値長上限は
    2^16-1 バイトである。
    """
    with pytest.raises(ValueError, match="implementation is too long"):
        Session.client("a" * IMPLEMENTATION_WIRE_LIMIT)


def test_quic_transport_accepts_authority_and_path_setup_options() -> None:
    """
    QUIC 直接接続では AUTHORITY と PATH を SETUP に載せられることを確認する。

    状態機械は接続方式ごとに載せられる Setup Option を検証する。I/O 層が選んだ方式を
    状態機械へ伝えないと、QUIC の SETUP が WebTransport の規則で拒否される
    (draft-ietf-moq-transport-23 §9.1.1 (AUTHORITY) / §9.1.2 (PATH))。
    """
    options = {
        moqt.SETUP_OPTION_AUTHORITY: b"127.0.0.1:14443",
        moqt.SETUP_OPTION_PATH: b"/live",
    }

    # 自側の SETUP を組み立てられれば、接続方式が正しく伝わっている
    assert Session.client("moqt-py", options, "quic").start()
    # server は AUTHORITY と PATH を送れない (§9.1.1 / §9.1.2) ため、載せずに組み立てる
    assert Session.server("moqt-py", None, "quic").start()


def test_qmux_transport_accepts_authority_and_path_setup_options() -> None:
    """
    QMux 接続では AUTHORITY と PATH を SETUP に載せられることを確認する。

    QMux は WebTransport ではないため、AUTHORITY と PATH を禁じる §9.1.1 / §9.1.2 の
    制限は適用されない。状態機械へ接続方式を WebTransport と誤って伝えると SETUP が
    拒否されるため、I/O 層が選んだ方式をそのまま伝える
    (draft-nandakumar-moq-qmux-moqt-00 §4.1 (Stream Mapping))。
    """
    options = {
        moqt.SETUP_OPTION_AUTHORITY: b"127.0.0.1:14443",
        moqt.SETUP_OPTION_PATH: b"/live",
    }

    # 自側の SETUP を組み立てられれば、接続方式が正しく伝わっている
    assert Session.client("moqt-py", options, "qmux").start()
    # server は AUTHORITY と PATH を送れない (§9.1.1 / §9.1.2) ため、載せずに組み立てる
    assert Session.server("moqt-py", None, "qmux").start()


def test_server_cannot_send_authority_or_path() -> None:
    """
    server role が AUTHORITY と PATH を送れないことを確認する。

    どちらも Client が自分の接続先を通知するための Setup Option である
    (draft-ietf-moq-transport-23 §9.1.1 (AUTHORITY) / §9.1.2 (PATH))。
    """
    with pytest.raises(RuntimeError, match="server MUST NOT send AUTHORITY"):
        Session.server("moqt-py", {moqt.SETUP_OPTION_AUTHORITY: b"127.0.0.1:14443"}, "quic")
    with pytest.raises(RuntimeError, match="server MUST NOT send PATH"):
        Session.server("moqt-py", {moqt.SETUP_OPTION_PATH: b"/live"}, "quic")


def test_webtransport_transport_rejects_authority_and_path_setup_options() -> None:
    """
    WebTransport では AUTHORITY と PATH を SETUP に載せられないことを確認する。

    §9.1.1 と §9.1.2 は、WebTransport でこれらを送ってはならないと定める。
    """
    options = {
        moqt.SETUP_OPTION_AUTHORITY: b"127.0.0.1:14443",
        moqt.SETUP_OPTION_PATH: b"/live",
    }

    for transport in ("wt-h2", "wt-h3"):
        with pytest.raises(RuntimeError, match="AUTHORITY MUST NOT be used with WebTransport"):
            Session.client("moqt-py", options, transport)


def test_unknown_transport_is_rejected() -> None:
    """未知の接続方式を拒否することを確認する。"""
    with pytest.raises(ValueError, match="transport must be"):
        Session.client("moqt-py", None, "spdy")


def test_setup_options_are_sent_and_observed() -> None:
    """
    SETUP で送った Setup Option が peer から参照できることを確認する。

    偶数型は varint、奇数型は長さ付きバイト列で表現する
    (draft-ietf-moq-transport-23 §9.1 (SETUP) / §16.4 (Setup Options))。
    MOQT_IMPLEMENTATION は `implementation` 引数が担う。
    """
    client = Session.client(
        "c",
        {
            moqt.SETUP_OPTION_MAX_AUTH_TOKEN_CACHE_SIZE: 16,
            moqt.SETUP_OPTION_AUTHORIZATION_TOKEN: {
                "kind": "use_value",
                "token_type": 1,
                "token_value": b"secret",
            },
        },
    )
    server = Session.server("s", {moqt.SETUP_OPTION_MAX_FILTER_RANGES: 8})

    # SETUP を受信する前は peer の Setup Option が分からない
    assert client.peer_setup_options() == {}

    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)
    client.receive_control(server_setup)

    assert client.peer_setup_options()[moqt.SETUP_OPTION_MOQT_IMPLEMENTATION] == b"s"
    assert client.peer_setup_options()[moqt.SETUP_OPTION_MAX_FILTER_RANGES] == 8
    assert server.peer_setup_options()[moqt.SETUP_OPTION_MOQT_IMPLEMENTATION] == b"c"
    assert server.peer_setup_options()[moqt.SETUP_OPTION_MAX_AUTH_TOKEN_CACHE_SIZE] == 16
    # AUTHORIZATION_TOKEN は Token 構造の辞書であり、複数指定できるためリストになる
    assert server.peer_setup_options()[moqt.SETUP_OPTION_AUTHORIZATION_TOKEN] == [
        {"kind": "use_value", "token_type": 1, "token_value": b"secret"}
    ]


def test_setup_option_rejects_moqt_implementation() -> None:
    """
    MOQT_IMPLEMENTATION を setup_options で二重に指定できないことを確認する。

    MOQT_IMPLEMENTATION は `implementation` 引数が担う
    (draft-ietf-moq-transport-23 §9.1.5 (MOQT IMPLEMENTATION))。
    """
    with pytest.raises(ValueError, match="MOQT_IMPLEMENTATION is specified"):
        Session.client("c", {moqt.SETUP_OPTION_MOQT_IMPLEMENTATION: b"other"})


def test_range_filter_requires_the_peer_to_declare_max_filter_ranges() -> None:
    """
    peer が MAX_FILTER_RANGES を宣言している場合だけ Range Filter を送れることを確認する。

    draft-ietf-moq-transport-23 §9.1.6 (MAX FILTER RANGES): Range Filter は
    自側 SETUP の MAX_FILTER_RANGES が 0 でない場合だけ許される。
    """
    # SetID=0 で Object ID 0..=1 を指定する Range Filter
    # (draft-ietf-moq-transport-23 §3.3.2 (Range Filters))。
    # パラメータの値は長さプレフィックスを含むエンコード済みの形である
    # (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))
    object_id_filter_body = bytes([0]) + encode_varint(0) + encode_varint(1)
    object_id_filter = encode_varint(len(object_id_filter_body)) + object_id_filter_body

    # 宣言が無ければ送信できない
    client, _server = _setup()
    with pytest.raises(RuntimeError, match="MAX_FILTER_RANGES"):
        client.send_subscribe([b"ns"], b"t", {moqt.PARAM_OBJECTID_FILTER: object_id_filter})

    # 宣言があれば送信できる
    client = Session.client("c")
    server = Session.server("s", {moqt.SETUP_OPTION_MAX_FILTER_RANGES: 8})
    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)
    client.receive_control(server_setup)

    events = client.send_subscribe([b"ns"], b"t", {moqt.PARAM_OBJECTID_FILTER: object_id_filter})
    assert [event.kind for event in events] == ["send_request"]


# ─── varint ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, b"\x00"),
        (127, b"\x7f"),
        (128, b"\x80\x80"),
        (16383, b"\xbf\xff"),
        (16384, b"\xc0\x40\x00"),
        (2**62 - 1, b"\xff\x3f\xff\xff\xff\xff\xff\xff\xff"),
        (2**62, b"\xff\x40\x00\x00\x00\x00\x00\x00\x00"),
        (2**64 - 1, b"\xff\xff\xff\xff\xff\xff\xff\xff\xff"),
    ],
    ids=[
        "zero",
        "7bit-max",
        "2byte-min",
        "2byte-max",
        "3byte-min",
        "9byte-min-1",
        "9byte-min",
        "max",
    ],
)
def test_encode_varint_uses_the_minimum_length(value: int, expected: bytes) -> None:
    """
    vi64 が先頭 1 ビット列の長さで最小バイト数にエンコードされることを確認する。

    先頭バイトの leading-1-bits がエンコード長を決める
    (draft-ietf-moq-transport-23 §8.1 (Variable-Length Integers) Table 3)。
    """
    assert encode_varint(value) == expected


@pytest.mark.parametrize(
    "value",
    [0, 127, 128, 16383, 16384, 2**28 - 1, 2**28, 2**62 - 1, 2**62, 2**64 - 1],
    ids=[
        "zero",
        "7bit-max",
        "2byte-min",
        "2byte-max",
        "3byte-min",
        "4byte-max",
        "5byte-min",
        "9byte-min-1",
        "9byte-min",
        "max",
    ],
)
def test_varint_round_trips(value: int) -> None:
    """
    vi64 の encode と decode が任意の u64 で往復することを確認する。

    消費バイト数がエンコード長と一致することも検証する。
    """
    encoded = encode_varint(value)
    decoded, consumed = decode_varint(encoded)
    assert decoded == value
    assert consumed == len(encoded)


def test_decode_varint_accepts_a_non_minimal_encoding() -> None:
    """
    非最小エンコーディングの vi64 を受理することを確認する。

    draft-ietf-moq-transport-23 Appendix A.5 (Since draft-ietf-moq-transport-17) は
    非最小エンコーディングを許容する。
    """
    # 2 バイト表現の 10xxxxxx xxxxxxxx で値 1 を表す。
    assert decode_varint(b"\x80\x01") == (1, 2)


def test_decode_varint_rejects_a_truncated_value() -> None:
    """
    途中で切れた vi64 を `ValueError` で拒否することを確認する。

    先頭バイトが 3 バイト表現を宣言しているのに 2 バイトしかない場合は
    デコードできない。
    """
    with pytest.raises(ValueError, match="unexpected end of buffer"):
        decode_varint(b"\xc0\x40")


def test_decode_varint_prefix_reports_an_incomplete_value_as_none() -> None:
    """
    途中で切れた vi64 を `None` として扱うことを確認する。

    ストリーム種別の判定では、続きの到着を待つために未完成であることを
    例外ではなく `None` で受け取る必要がある。
    """
    assert decode_varint_prefix(b"") is None
    assert decode_varint_prefix(b"\xc0\x40") is None
    assert decode_varint_prefix(b"\xc0\x40\x00") == (16384, 3)


# ─── 制御メッセージのデコード ───────────────────────────────


def test_decode_message_reads_a_setup_from_the_wire() -> None:
    """
    制御ストリームの生バイト列から SETUP をデコードできることを確認する。

    `moqt.moqt.decode_message` はセッションを介さずにメッセージ 1 件を取り出す。
    制御ストリームの先頭 varint は SETUP メッセージの Type であり、
    ストリーム種別を兼ねる。
    """
    server = Session.server("moqt-py-test-server")
    data = server.start()

    message, consumed = decode_message(data)

    assert message.kind == "setup"
    assert message.type_id == 0x2F00
    # SETUP は request ではないため Request ID を持たない。
    assert message.request_id is None
    assert message.raw == data[:consumed]
    assert b"moqt-py-test-server" in data


def test_decode_message_consumes_exactly_one_message() -> None:
    """
    連結された制御メッセージから 1 件だけを取り出すことを確認する。

    制御ストリームはメッセージを連結して運ぶため、消費バイト数を使って
    次のメッセージの位置が分かる必要がある。
    """
    client = Session.client("c")
    server = Session.server("moqt-py-test-server")
    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)
    client.receive_control(server_setup)

    # SETUP 交換が済むと GOAWAY を送れるようになる。
    first = server_setup
    goaway = _event_data(server.send_goaway(b"", 5000)[0])

    message, consumed = decode_message(first + goaway)

    assert message.kind == "setup"
    assert consumed == len(first)

    following, following_consumed = decode_message((first + goaway)[consumed:])
    assert following.kind == "goaway"
    assert following_consumed == len(goaway)
    assert following.body["timeout"] == 5000


def test_decode_message_rejects_a_truncated_message() -> None:
    """
    本文が揃っていない制御メッセージを `ValueError` で拒否することを確認する。

    エラーメッセージには期待バイト数と実際のバイト数が入る。
    """
    data = Session.server("moqt-py-test-server").start()
    truncated = data[:-1]

    with pytest.raises(
        ValueError, match=rf"expected {len(data)} bytes, got {len(truncated)} bytes"
    ):
        decode_message(truncated)


def test_decode_message_reports_a_missing_header_as_incomplete() -> None:
    """
    Type の直後で切れた入力を未完成として拒否することを確認する。

    Length (vi64) が揃わないとメッセージ長が決まらないため、その旨を報告する。
    """
    with pytest.raises(ValueError, match="do not fit in 3 bytes"):
        decode_message(b"\xaf\x00\xaf")


def test_message_equality_is_based_on_the_wire_bytes() -> None:
    """
    同じバイト列から作った `Message` が等しいと判定されることを確認する。

    `Message` は frozen な値オブジェクトであり、テストで受信結果を
    期待値と比較するために使う。
    """
    data = Session.server("moqt-py-test-server").start()

    first, _ = decode_message(data)
    second, _ = decode_message(data)

    assert first == second
    assert first != "setup"
    assert "kind=setup" in repr(first)


@pytest.mark.parametrize(
    ("type_id", "kind"),
    [
        (0x06, "publish_namespace"),
        (0x50, "subscribe_namespace"),
        (0x51, "subscribe_tracks"),
    ],
)
def test_decode_message_decodes_a_namespace_request(type_id: int, kind: str) -> None:
    """
    namespace の発見・告知 request を種別ごとの本体にデコードすることを確認する。

    PUBLISH_NAMESPACE (0x06) / SUBSCRIBE_NAMESPACE (0x50) / SUBSCRIBE_TRACKS (0x51) は
    共通して Request ID (vi64) + Track Namespace Prefix + Parameters を運ぶ
    (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) /
    §9.14 (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS))。
    """
    # Request ID 3 + Track Namespace Prefix (["ns"]) + Parameters (0 件)
    body = encode_varint(3) + encode_varint(1) + encode_varint(2) + b"ns" + encode_varint(0)
    data = encode_varint(type_id) + encode_varint(len(body)) + body

    message, consumed = decode_message(data)

    assert message.kind == kind
    assert message.type_id == type_id
    assert message.request_id == 3
    assert message.body == {
        "request_id": 3,
        "track_namespace": [b"ns"],
        "parameters": {},
    }
    assert message.raw == data
    assert consumed == len(data)


@pytest.mark.parametrize(
    ("type_id", "kind", "body", "expected_body"),
    [
        # NAMESPACE (0x08): Track Namespace Suffix (["ns"]) + Parameters (0 件)
        (
            0x08,
            "namespace",
            b"\x01\x02ns\x00",
            {"track_namespace_suffix": [b"ns"], "parameters": {}},
        ),
        # NAMESPACE_DONE (0x0E): Track Namespace Suffix (["ns"]) だけ
        (0x0E, "namespace_done", b"\x01\x02ns", {"track_namespace_suffix": [b"ns"]}),
        # PUBLISH_SKIPPED (0x0F): Track Namespace Suffix + Track Name ("t")
        (
            0x0F,
            "publish_skipped",
            b"\x01\x02ns\x01t",
            {"track_namespace_suffix": [b"ns"], "track_name": b"t"},
        ),
    ],
)
def test_decode_message_decodes_a_namespace_response(
    type_id: int, kind: str, body: bytes, expected_body: dict[str, object]
) -> None:
    """
    Request ID を持たない namespace の応答メッセージをデコードすることを確認する。

    NAMESPACE / NAMESPACE_DONE / PUBLISH_SKIPPED は SUBSCRIBE_NAMESPACE と
    SUBSCRIBE_TRACKS の応答 stream で届き、ワイヤに Request ID を含まない。運ぶのは
    要求の Track Namespace Prefix の後ろの suffix だけである
    (draft-ietf-moq-transport-23 §9.15 (NAMESPACE) / §9.16 (NAMESPACE_DONE) /
    §9.18 (PUBLISH_SKIPPED))。
    """
    data = encode_varint(type_id) + encode_varint(len(body)) + body

    message, consumed = decode_message(data)

    assert message.kind == kind
    assert message.type_id == type_id
    assert message.request_id is None
    assert message.body == expected_body
    assert message.raw == data
    assert consumed == len(data)


# ─── ストリーム種別の判定 ───────────────────────────────────


@pytest.mark.parametrize(
    ("type_id", "expected"),
    [
        (0x2F00, None),
        (0x05, "fetch"),
        (0x10, "subgroup"),
        (0x30, "subgroup"),
        (0x7F, "subgroup"),
        (0x132B3E28, "padding"),
        (0x08, None),
        (0x00, None),
        (0x99, None),
    ],
    ids=[
        "setup",
        "fetch",
        "subgroup-0x10",
        "subgroup-0x30",
        "subgroup-0x7f",
        "padding",
        "bit4-clear",
        "unassigned",
        "unknown",
    ],
)
def test_classify_data_stream_type(type_id: int, expected: str | None) -> None:
    """
    stream type の varint からデータストリームの種別を判定することを確認する。

    制御ストリームと未知の値は `None` になる。subgroup は bit4 が立つ値である。
    (draft-ietf-moq-transport-23 §6.4.1 (Unidirectional Streams) Table 2)
    """
    assert classify_data_stream_type(type_id) == expected


def test_setup_stream_type_returns_the_control_stream_type() -> None:
    """
    制御ストリームの stream type が SETUP (0x2F00) であることを確認する。

    (draft-ietf-moq-transport-23 §6.4.1 (Unidirectional Streams) Table 2)
    """
    assert setup_stream_type() == 0x2F00


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (encode_varint(PADDING_DATAGRAM_TYPE) + b"\x00", True),
        (b"\x00\x00", False),
        (b"", False),
    ],
    ids=["padding", "object", "empty"],
)
def test_is_padding_datagram(data: bytes, expected: bool) -> None:
    """
    データグラムの先頭 varint からパディングかを判定することを確認する。

    データグラムは stream type を持たないため、先頭の varint だけで判定する。
    (draft-ietf-moq-transport-23 §11.5.2 (Padding Datagrams))
    """
    assert is_padding_datagram(data) is expected


# ─── request の往復 ─────────────────────────────────────────


def test_track_status_round_trip() -> None:
    """TRACK_STATUS に publisher が TRACK_STATUS_OK で応答することを確認する。

    draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS): "The receiver of a TRACK_STATUS
    message treats it identically as if it had received a SUBSCRIBE message, except it
    does not create downstream subscription state or send any Objects. If successful, the
    publisher responds with a TRACK_STATUS_OK with the same parameters and Track Properties
    it would have set in a SUBSCRIBE_OK." 応答のあと bidi stream は FIN で閉じる。
    """
    client, server = _setup()
    events = client.send_track_status([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)

    # publisher 側は TRACK_STATUS を request として受理する
    received = server.receive_request_stream(4, _message_data(events[0]), "peer")
    assert [event.kind for event in received] == ["track_status"]
    body = received[0].message
    assert body is not None
    assert body["track_namespace"] == [b"ns"]
    assert body["track_name"] == b"t"

    # TRACK_STATUS_OK は Track Properties を運び、送信後に FIN で閉じる
    ok = server.send_request_ok(request_id, {}, {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 128})
    assert [event.kind for event in ok] == ["send_on_stream"]
    assert ok[0].fin is True

    # requester 側は応答を request_ok として観測し、Track Properties も受け取る
    response = client.receive_request_stream(4, _message_data(ok[0]), "local")
    assert [event.kind for event in response] == ["request_ok"]
    assert response[0].track_properties == {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 128}
    assert client.track_status_request(request_id) == {
        "request_id": request_id,
        "namespace": [b"ns"],
        "track_name": b"t",
        "response": "ok",
        "largest_location": None,
        "expires_ms": None,
        "terminated": False,
    }


def test_track_status_ok_is_empty_when_include_properties_is_zero() -> None:
    """`INCLUDE_PROPERTIES=0` の TRACK_STATUS_OK が Track Properties を空にすることを確認する。

    draft-ietf-moq-transport-23 §9.19.22 (INCLUDE_PROPERTIES Parameter): "If
    INCLUDE_PROPERTIES is 0, the Track Properties are still present in the message, but
    they SHOULD be empty." 空化は受信した要求の値で判断するため、応答側が渡した
    Track Properties はそのままでは送られない。
    """
    client, server = _setup()
    events = client.send_track_status([b"ns"], b"t", {moqt.PARAM_INCLUDE_PROPERTIES: b"\x00"})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    ok = server.send_request_ok(request_id, {}, {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 128})

    assert ok[0].message is not None
    assert ok[0].message["track_properties"] == {}
    response = client.receive_request_stream(4, _message_data(ok[0]), "local")
    assert response[0].track_properties == {}


def test_track_status_entry_is_terminated_when_the_requester_cancels() -> None:
    """応答前に requester が cancel した TRACK_STATUS を回収できることを確認する。

    draft-ietf-moq-transport-23 §6.4.2.3 (Request Cancellation and Rejection): 自側が
    publisher (responder) の TRACK_STATUS は、応答を送る前に stream が終端すると応答を
    送れなくなる。状態機械は entry を終端済みとして記録するため、アプリは回収できる。
    応答を送れない entry は購読や fetch と同じく drain の blocker にしない。blocker の
    判定条件は回収 ( `forget_track_status` ) の受理条件と共通であり、応答済みか終端済みなら
    回収前でも drain を妨げない。entry 自体は回収するまで状態照会に残る。
    """
    client, server = _setup()
    events = client.send_track_status([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    before = server.track_status_request(request_id)
    assert before is not None
    assert before["response"] == "pending"
    assert before["terminated"] is False

    # requester が RESET_STREAM で cancel する
    server.receive_request_stream_closed(4, True, moqt.STREAM_CANCELLED)

    entry = server.track_status_request(request_id)
    assert entry is not None
    # 応答は送っていないが、終端したため応答は送れない
    assert entry["response"] == "pending"
    assert entry["terminated"] is True
    # 応答を送れない entry は回収前でも drain を妨げない
    assert server.goaway_drain_ready() is True

    # 終端した entry を回収すると状態照会から消える
    assert server.forget_track_status(request_id) is True
    assert server.track_status_request(request_id) is None
    assert server.goaway_drain_ready() is True


def test_request_stream_goaway_timeout_terminates_the_request() -> None:
    """request stream 上の GOAWAY の deadline 満了で request が終端することを確認する。

    draft-ietf-moq-transport-23 §9.2 (GOAWAY): "When sent on a request stream, the sender
    SHOULD reset the stream with GOING_AWAY after the indicated timeout." また同節は
    request stream 上の GOAWAY を request の receiver だけに許可する。SUBSCRIBE の
    receiver は publisher であるため、server が GOAWAY を送る。
    reset の時点でまだ終端していない request は応答を送れないため、状態機械が終端として
    通知する。deadline は送信時の時刻を基準に決まるため、tick で時刻を挿入してから送る。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    events = _terminate_by_goaway_timeout(server, request_id, "subscribe")

    # reset と終端が 1 回ずつ出る
    assert [event.kind for event in events] == [
        "reset_request_stream",
        "request_terminated",
    ]
    assert events[0].request_id == request_id
    assert events[0].code == moqt.STREAM_GOING_AWAY
    subscription = server.subscription(request_id)
    assert subscription is not None
    assert subscription["state"] == "terminated"
    assert server.goaway_drain_ready() is True

    # 満了後の tick では reset も終端通知も再発行しない
    assert server.tick(2000) == []


def test_request_stream_goaway_timeout_absorbs_late_messages() -> None:
    """GOAWAY の deadline 満了で終端した request への遅延メッセージを吸収することを確認する。

    request stream は方向ごとに独立に閉じるため (draft-ietf-moq-transport-23 §6.4.2.2
    (Graceful Request Stream Closure))、receiver 側の reset 後も requester の送信方向は
    開いたままである。requester が GOAWAY や reset を観測する前に送った REQUEST_UPDATE は
    正当な traffic であり、ROLE_VIOLATION でセッションを閉じず、状態遷移もさせずに受理する
    (draft-ietf-moq-transport-23 §9.5 (REQUEST_UPDATE))。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    # REQUEST_UPDATE は Established subscription にだけ送れるため、先に購読を成立させる
    ok = server.send_subscribe_ok(request_id, 1, {}, {})
    client.receive_request_stream(4, _message_data(ok[0]), "local")

    _terminate_by_goaway_timeout(server, request_id, "subscribe")

    # requester は REQUEST_UPDATE を送れる。終端済みの receiver は吸収する
    update = client.send_request_update(request_id, {})
    assert [
        event.kind for event in server.receive_request_stream(4, _message_data(update[0]), "peer")
    ] == []
    assert server.state() == "established"


def test_request_stream_goaway_timeout_absorbs_a_late_peer_reset() -> None:
    """GOAWAY の deadline 満了で終端した request への遅延 RESET_STREAM を吸収することを確認する。

    reset するのは自側の送信方向だけであり、peer は自側の reset を観測する前に自身の送信方向を
    閉じうる (draft-ietf-moq-transport-23 §6.4.2.2 (Graceful Request Stream Closure))。
    終端済みの request への 1 回目の終端通知は no-op で吸収し、終端理由を二重に通知しない。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    _terminate_by_goaway_timeout(server, request_id, "subscribe")

    assert server.receive_request_stream_closed(4, True, 0) == []
    assert server.state() == "established"


def test_track_status_request_does_not_create_subscription_state() -> None:
    """TRACK_STATUS が購読状態も Track Alias も作らないことを確認する。

    draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS): "Track Alias is not used."
    状態機械が TRACK_STATUS を購読として扱うと、購読の状態照会に現れてしまう。
    """
    client, server = _setup()
    events = client.send_track_status([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    assert server.subscription(request_id) is None
    assert server.track_status_request(request_id) is not None


def _namespace_request(type_id: int, body: bytes) -> bytes:
    """namespace の発見・告知 request の制御メッセージを組み立てる。

    制御メッセージは Type (vi64) + Length (vi64) + Message Body の順に
    直列化する (draft-ietf-moq-transport-23 §9 (Control Messages))。
    """
    return encode_varint(type_id) + encode_varint(len(body)) + body


def _namespace_request_body(
    request_id: int,
    namespace: tuple[bytes, ...],
    parameters: bytes,
) -> bytes:
    """namespace の発見・告知 request の本体を組み立てる。

    PUBLISH_NAMESPACE / SUBSCRIBE_NAMESPACE / SUBSCRIBE_TRACKS は共通して
    Request ID (vi64) + Track Namespace Prefix + Parameters を運ぶ
    (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) / §9.14
    (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS))。`parameters` は
    Number of Parameters (vi64) を含むエンコード済みのブロックである。
    """
    body = encode_varint(request_id) + encode_varint(len(namespace))
    for field in namespace:
        body += encode_varint(len(field)) + field
    return body + parameters


def _parameter_block(*entries: bytes) -> bytes:
    """Message Parameters のブロックを組み立てる。

    Number of Parameters (vi64) + KVP の並びである
    (draft-ietf-moq-transport-23 §9.19 (Control Message Parameters))。
    """
    return encode_varint(len(entries)) + b"".join(entries)


def _kvp(param_type: int, value: bytes, previous_type: int = 0) -> bytes:
    """Message Parameter の KVP を 1 件組み立てる。

    Type は直前の Type との差分 (delta) でエンコードする。`value` は型に応じた
    ワイヤ表現を呼び出し側が渡す (draft-ietf-moq-transport-23 §8.3
    (Key-Value-Pair Structure))。
    """
    return encode_varint(param_type - previous_type) + value


def _authorization_token_use_value(token_type: int, token_value: bytes) -> bytes:
    """USE_VALUE の AUTHORIZATION_TOKEN 構造を組み立てる。

    Alias Type (vi64) 3 = USE_VALUE の後ろに Token Type (vi64) と Token Value が
    続く (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
    """
    return encode_varint(3) + encode_varint(token_type) + token_value


def _authorization_token_register(alias: int, token_type: int, token_value: bytes) -> bytes:
    """REGISTER の AUTHORIZATION_TOKEN 構造を組み立てる。

    Alias Type (vi64) 1 = REGISTER の後ろに Alias (vi64) と Token Type (vi64) と
    Token Value が続く
    (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
    """
    return encode_varint(1) + encode_varint(alias) + encode_varint(token_type) + token_value


@pytest.mark.parametrize(
    ("type_id", "kind"),
    [
        (0x06, "publish_namespace"),
        (0x50, "subscribe_namespace"),
        (0x51, "subscribe_tracks"),
    ],
)
def test_namespace_request_is_offered_to_the_application(type_id: int, kind: str) -> None:
    """
    namespace の発見・告知 request を状態機械がアプリへ通知することを確認する。

    draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) /
    §9.14 (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS) は、アプリが
    REQUEST_OK または REQUEST_ERROR で 1 通だけ応答することを要求する。
    状態機械は自動で応答しないため、受信はイベントとして通知される。
    本体は Request ID + Track Namespace Prefix + Parameters である。
    """
    _client, server = _setup()
    body = _namespace_request_body(0, (b"ns",), _parameter_block())
    data = _namespace_request(type_id, body)

    events = server.receive_request_stream(4, data, "peer")

    # namespace request のメッセージイベントは 1 件だけ通知される
    assert [event.kind for event in events] == [kind]
    assert events[0].request_id == 0
    assert events[0].message == {
        "request_id": 0,
        "track_namespace": [b"ns"],
        "parameters": {},
    }
    # 生バイト列はそのまま中継できる形で保持する
    assert _message_data(events[0]) == data
    assert server.established is True

    # アプリの応答は REQUEST_ERROR + FIN として送信される
    rejected = server.send_request_error(0, moqt.REQUEST_NOT_SUPPORTED, 0, "not supported")
    assert [event.kind for event in rejected] == ["send_on_stream"]
    assert rejected[0].fin is True
    response, _ = decode_message(_message_data(rejected[0]))
    assert response.kind == "request_error"
    assert response.body["error_code"] == moqt.REQUEST_NOT_SUPPORTED
    # 拒否は request 単位であり、セッションは維持する
    assert server.established is True


def test_namespace_response_message_cannot_start_a_request_stream() -> None:
    """
    応答専用の namespace メッセージを request として受信するとセッションを閉じることを確認する。

    NAMESPACE (0x08) は SUBSCRIBE_NAMESPACE の応答 stream でだけ届くメッセージであり、
    Request ID も持たない。request stream の先頭に届くのはプロトコル違反である
    (draft-ietf-moq-transport-23 §9.15 (NAMESPACE))。
    """
    _client, server = _setup()
    # Type (vi64) 0x08 + Length (vi64) 4 +
    # Message Body (Track Namespace Suffix ["ns"] + 0 件の Parameters)
    data = _namespace_request(0x08, b"\x01\x02ns\x00")

    with pytest.raises(RuntimeError, match="unsupported request message in current phase"):
        server.receive_request_stream(4, data, "peer")

    # 終端通知の処理でセッションの終了が観測できる
    events = server.receive_request_stream_closed(4, False, None)
    assert [(event.kind, event.code) for event in events] == [
        ("close", moqt.SESSION_UNEXPECTED_MESSAGE)
    ]
    assert server.established is False


def test_truncated_publish_namespace_body_is_rejected() -> None:
    """
    本体が途中で切れた PUBLISH_NAMESPACE をデコード時に拒否することを確認する。

    Request ID の後で切れた本体は Track Namespace Prefix を読めないため、
    制御メッセージのデコードが失敗する。moqt-py は状態機械へ渡す前に制御メッセージを
    デコードするため、セッションの状態は変わらない
    (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) / §8.7 (Track Namespace
    Structure))。
    """
    _client, server = _setup()
    # Request ID 0 だけで、Track Namespace Prefix 以降が無い
    data = _namespace_request(0x06, encode_varint(0))

    with pytest.raises(RuntimeError, match="malformed message"):
        server.receive_request_stream(4, data, "peer")

    assert [
        (event.kind, event.code) for event in server.receive_request_stream_closed(4, False, None)
    ] == []
    assert server.established is True


def test_publish_namespace_with_a_disallowed_parameter_is_rejected() -> None:
    """
    PUBLISH_NAMESPACE に許可されないパラメータを入れるとデコード時に拒否することを確認する。

    draft-ietf-moq-transport-23 §9.19.1 (Parameter Scope): メッセージ型ごとに許可される
    パラメータ以外の受信は PROTOCOL_VIOLATION で閉じる (MUST)。PUBLISH_NAMESPACE が
    許可するのは AUTHORIZATION_TOKEN だけである (§9.13 (PUBLISH_NAMESPACE))。
    """
    _client, server = _setup()
    # PAUSED (0x11) は uint8 のパラメータであり、PUBLISH_NAMESPACE では許可されない
    parameters = _parameter_block(_kvp(moqt.PARAM_PAUSED, b"\x01"))
    body = _namespace_request_body(0, (b"ns",), parameters)

    with pytest.raises(RuntimeError, match="invalid parameter encoding"):
        server.receive_request_stream(4, _namespace_request(0x06, body), "peer")

    assert [
        (event.kind, event.code) for event in server.receive_request_stream_closed(4, False, None)
    ] == []
    assert server.established is True


def test_publish_namespace_with_a_broken_parameter_value_is_rejected() -> None:
    """
    パラメータの値の直列化が壊れている PUBLISH_NAMESPACE を拒否することを確認する。

    draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure): 長さ付きの値で宣言長が
    残りバイトを超える場合は KEY_VALUE_FORMATTING_ERROR である。
    """
    _client, server = _setup()
    # AUTHORIZATION_TOKEN の値長を 5 と宣言しているが、実体は 1 バイトしか無い
    parameters = _parameter_block(_kvp(moqt.PARAM_AUTHORIZATION_TOKEN, b"\x05\x00"))
    body = _namespace_request_body(0, (b"ns",), parameters)

    with pytest.raises(RuntimeError, match="value length exceeds remaining buffer"):
        server.receive_request_stream(4, _namespace_request(0x06, body), "peer")

    assert [
        (event.kind, event.code) for event in server.receive_request_stream_closed(4, False, None)
    ] == []
    assert server.established is True


def test_publish_namespace_with_a_duplicate_authorization_token_is_rejected() -> None:
    """
    内容が重複する AUTHORIZATION_TOKEN を持つ PUBLISH_NAMESPACE を拒否することを確認する。

    draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression): alias 解決後の
    (Token Type, Token Value) が重複するメッセージは MALFORMED_AUTH_TOKEN で拒否する
    (MUST)。request 単位の拒否であり、セッションは維持する。REGISTER を含めると
    token cache への適用が先に走るため、重複は USE_VALUE で作る。
    """
    _client, server = _setup()
    token = _authorization_token_use_value(1, b"x")
    value = encode_varint(len(token)) + token
    # 同じ USE_VALUE を 2 件並べる。2 件目の Type は差分 0 でエンコードする
    parameters = _parameter_block(
        _kvp(moqt.PARAM_AUTHORIZATION_TOKEN, value),
        _kvp(
            moqt.PARAM_AUTHORIZATION_TOKEN,
            value,
            previous_type=moqt.PARAM_AUTHORIZATION_TOKEN,
        ),
    )
    body = _namespace_request_body(0, (b"ns",), parameters)

    events = server.receive_request_stream(4, _namespace_request(0x06, body), "peer")

    assert [event.kind for event in events] == ["publish_namespace", "send_on_stream"]
    assert events[0].message == {
        "request_id": 0,
        "track_namespace": [b"ns"],
        "parameters": {moqt.PARAM_AUTHORIZATION_TOKEN: [value, value]},
    }
    rejection = events[1].message
    assert rejection is not None
    assert rejection["error_code"] == moqt.REQUEST_MALFORMED_AUTH_TOKEN
    # REQUEST_ERROR は request の拒否であり、送信後に FIN で stream を閉じる
    assert events[1].fin is True
    # セッションは閉じない
    assert server.established is True


def test_publish_namespace_registering_an_overflowing_token_closes_the_session() -> None:
    """
    MAX_AUTH_TOKEN_CACHE_SIZE を超える REGISTER はセッションを閉じることを確認する。

    draft-ietf-moq-transport-23 §9.1.3 (MAX_AUTH_TOKEN_CACHE_SIZE): 1 件あたり 16 バイト +
    Token Value のバイト数で数える。自側が MAX_AUTH_TOKEN_CACHE_SIZE を宣言していない
    場合の上限は 0 であるため、REGISTER 1 件でも超過する
    (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
    """
    _client, server = _setup()
    token = _authorization_token_register(0, 1, b"x")
    value = encode_varint(len(token)) + token
    parameters = _parameter_block(_kvp(moqt.PARAM_AUTHORIZATION_TOKEN, value))
    body = _namespace_request_body(0, (b"ns",), parameters)

    with pytest.raises(RuntimeError, match="REGISTER exceeds cache size"):
        server.receive_request_stream(4, _namespace_request(0x06, body), "peer")

    events = server.receive_request_stream_closed(4, False, None)
    assert [(event.kind, event.code) for event in events] == [
        ("close", moqt.SESSION_AUTH_TOKEN_CACHE_OVERFLOW)
    ]
    assert server.established is False


def test_publish_namespace_is_rejected_with_going_away_after_goaway() -> None:
    """
    GOAWAY 送信後の PUBLISH_NAMESPACE を GOING_AWAY で拒否することを確認する。

    draft-ietf-moq-transport-23 §9.2 (GOAWAY): "a publisher MAY reject new requests
    after sending a GOAWAY" の拒否コードは GOING_AWAY である。
    """
    _client, server = _setup()
    server.send_goaway(b"", 5000)
    body = _namespace_request_body(0, (b"ns",), _parameter_block())

    events = server.receive_request_stream(4, _namespace_request(0x06, body), "peer")

    assert [event.kind for event in events] == ["publish_namespace", "send_on_stream"]
    rejection = events[1].message
    assert rejection is not None
    assert rejection["error_code"] == moqt.REQUEST_GOING_AWAY
    assert events[1].fin is True
    # 拒否は request 単位であり、セッションは維持する
    assert server.established is True


def test_publish_namespace_for_reserved_namespace_is_rejected_with_does_not_exist() -> None:
    """
    予約名前空間への PUBLISH_NAMESPACE を DOES_NOT_EXIST で拒否することを確認する。

    draft-ietf-moq-transport-23 §2.4.3 (Reserved Namespaces): `.` 単独の Track Namespace
    への request は DOES_NOT_EXIST で拒否する (MUST)。§6.5 (Session-Level Tracks and
    Namespaces): 未認識のセッション名前空間 `.session` への request も同じコードで
    拒否する (MUST)。どちらも request 単位の拒否であり、セッションは維持する。
    """
    for namespace in ((b".",), (b".session",)):
        # Request ID はセッションごとに重複できないため、名前空間ごとにセッションを作る
        _client, server = _setup()
        body = _namespace_request_body(0, namespace, _parameter_block())

        events = server.receive_request_stream(4, _namespace_request(0x06, body), "peer")

        assert [event.kind for event in events] == ["publish_namespace", "send_on_stream"]
        rejection = events[1].message
        assert rejection is not None
        assert rejection["error_code"] == moqt.REQUEST_DOES_NOT_EXIST
        assert events[1].fin is True
        assert server.established is True


def test_subscribe_tracks_with_invalid_range_filter_is_rejected() -> None:
    """
    MAX_FILTER_RANGES を超える Range Filter を持つ SUBSCRIBE_TRACKS を INVALID_FILTER で拒否する。

    draft-ietf-moq-transport-23 §3.3.2 (Range Filters): MAX_FILTER_RANGES を宣言して
    いない場合、Range を 1 つ以上持つ Range Filter は INVALID_FILTER で拒否する (MUST)。
    SUBSCRIBE_TRACKS (0x51) は Range Filter を載せられる
    (§9.17 (SUBSCRIBE_TRACKS))。
    """
    _client, server = _setup()
    # SetID=0 で Object ID 0..=1 を指定する OBJECTID_FILTER (Range 1 個)
    # (draft-ietf-moq-transport-23 §3.3.2 (Range Filters))。値は長さプレフィックスを
    # 含むエンコード済みの形である (§8.3 (Key-Value-Pair Structure))
    filter_body = bytes([0]) + encode_varint(0) + encode_varint(1)
    filter_value = encode_varint(len(filter_body)) + filter_body
    parameters = _parameter_block(_kvp(moqt.PARAM_OBJECTID_FILTER, filter_value))
    body = _namespace_request_body(0, (b"ns",), parameters)

    events = server.receive_request_stream(4, _namespace_request(0x51, body), "peer")

    assert [event.kind for event in events] == ["subscribe_tracks", "send_on_stream"]
    rejection = events[1].message
    assert rejection is not None
    assert rejection["error_code"] == moqt.REQUEST_INVALID_FILTER
    assert events[1].fin is True
    # セッションは閉じない
    assert server.established is True


def test_subscribe_tracks_update_and_termination_are_reported() -> None:
    """
    SUBSCRIBE_TRACKS の更新と終了がイベントとして通知されることを確認する。

    peer からの REQUEST_UPDATE を適用すると、更新後の namespace prefix と累積パラメータを
    載せた `subscribe_tracks_updated` が発行される。request stream の終端では
    `subscribe_tracks_terminated` が発行される
    (draft-ietf-moq-transport-23 §9.17 (SUBSCRIBE_TRACKS) /
    §9.5 (REQUEST_UPDATE))。
    """
    _client, server = _setup()
    # SUBSCRIBE_TRACKS (0x51) を peer から受け取る。parameters は空である
    body = _namespace_request_body(0, (b"ns",), _parameter_block())
    events = server.receive_request_stream(4, _namespace_request(0x51, body), "peer")
    assert [event.kind for event in events] == ["subscribe_tracks"]
    request_id = events[0].request_id
    assert request_id is not None
    # REQUEST_OK を返して購読を確立する
    server.send_request_ok(request_id, {}, {})

    # peer が同じ request stream で REQUEST_UPDATE (PAUSED=1) を送る。
    # REQUEST_UPDATE の本体は Request ID (vi64) + Parameters である。REQUEST_UPDATE は
    # 独立した Request ID を消費するため、対象の SUBSCRIBE_TRACKS とは別の Request ID を
    # 載せる (draft-ietf-moq-transport-23 §6.4.2.1 (Request ID) /
    # §9.5 (REQUEST_UPDATE))。peer (client) の Request ID は偶数である。
    update_body = encode_varint(2) + _parameter_block(_kvp(moqt.PARAM_PAUSED, b"\x01"))
    received = server.receive_request_stream(4, _namespace_request(0x02, update_body), "peer")
    # 受信した REQUEST_UPDATE は namespace 系 request のため状態機械が自動で受理し、
    # REQUEST_OK の送信と更新後の内容の通知を続けて発行する。アプリの応答は要らない
    assert [event.kind for event in received] == ["send_on_stream", "subscribe_tracks_updated"]
    updated = [event for event in received if event.kind == "subscribe_tracks_updated"]
    assert len(updated) == 1
    assert updated[0].request_id == request_id
    assert updated[0].message == {"track_namespace": [b"ns"]}
    assert updated[0].parameters == {moqt.PARAM_PAUSED: b"\x01"}

    # 予約名前空間 (`.` 単独) を指す prefix 更新は状態機械が REQUEST_ERROR で拒否し、
    # SUBSCRIBE_TRACKS の終了を通知する
    # (draft-ietf-moq-transport-23 §2.4.3 (Reserved Namespaces))。
    # TRACK_NAMESPACE_PREFIX の値はフィールド数 (vi64) と各フィールドの長さ (vi64) + 本体である
    # (draft-ietf-moq-transport-23 §9.19.20 (TRACK_NAMESPACE_PREFIX Parameter))。
    prefix_value = encode_varint(1) + encode_varint(1) + b"."
    rejected_body = encode_varint(4) + _parameter_block(
        _kvp(moqt.PARAM_TRACK_NAMESPACE_PREFIX, prefix_value)
    )
    rejected = server.receive_request_stream(4, _namespace_request(0x02, rejected_body), "peer")
    assert "send_on_stream" in [event.kind for event in rejected]
    terminated_events = [event for event in rejected if event.kind == "subscribe_tracks_terminated"]
    assert len(terminated_events) == 1
    assert terminated_events[0].request_id == request_id

    # 拒否後に peer が request stream を FIN で閉じても終了通知を重ねて発行しない
    terminated = server.receive_request_stream_closed(4, False, None)
    assert [event for event in terminated if event.kind == "subscribe_tracks_terminated"] == []


def test_request_error_redirect_round_trips() -> None:
    """
    REQUEST_ERROR の Redirect が encode / decode を往復することを確認する。

    draft-ietf-moq-transport-23 §9.4.1 (Redirect Structure): Redirect は接続先 URI と
    Redirect target (Track Namespace + Track Name) を運ぶ。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    rejected = server.send_request_error(
        request_id,
        moqt.REQUEST_REDIRECT,
        0,
        "moved",
        (b"moqt://example.com:4433/live", [b"ns"], b"t"),
    )

    assert [event.kind for event in rejected] == ["send_on_stream"]
    response, _ = decode_message(_message_data(rejected[0]))
    assert response.kind == "request_error"
    assert response.body["error_code"] == moqt.REQUEST_REDIRECT
    assert response.body["redirect"] == {
        "connect_uri": b"moqt://example.com:4433/live",
        "track_namespace": [b"ns"],
        "track_name": b"t",
    }


def test_request_error_redirect_rejects_an_over_long_full_track_name() -> None:
    """
    Redirect target が Full Track Name の上限を超える REQUEST_ERROR を拒否することを確認する。

    draft-ietf-moq-transport-23 §8.7 (Track Namespace Structure): Full Track Name
    (Track Namespace + Track Name) は 4096 バイトまでである。Redirect target は
    Full Track Name そのものなので、超える値は encode で拒否される。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    # Track Namespace は [b"ns"] (2 バイト) なので、Track 名は 4094 バイトまで入る
    limit = 4096 - len(b"ns")
    accepted = server.send_request_error(
        request_id,
        moqt.REQUEST_REDIRECT,
        0,
        "moved",
        (b"moqt://example.com", [b"ns"], b"a" * limit),
    )
    assert [event.kind for event in accepted] == ["send_on_stream"]

    # 上限を 1 バイト超えると encode が拒否する
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    with pytest.raises(RuntimeError, match="full track name exceeds 4096 bytes"):
        server.send_request_error(
            request_id,
            moqt.REQUEST_REDIRECT,
            0,
            "moved",
            (b"moqt://example.com", [b"ns"], b"a" * (limit + 1)),
        )


def test_subscribe_accepts_the_rendezvous_timeout_parameter() -> None:
    """
    SUBSCRIBE が RENDEZVOUS_TIMEOUT を定義済みパラメータとして受理することを確認する。

    draft-ietf-moq-transport-23 §9.19 (Control Message Parameters) は未知名の
    パラメータを PROTOCOL_VIOLATION とする。RENDEZVOUS_TIMEOUT (0x04) は §16.7 の
    Table 13 に定義済みであるため、relay 専用の機構であっても受信は拒否しない。
    値は varint であり、アプリは `decode_parameter` で解釈できる。
    """
    client, server = _setup()
    events = client.send_subscribe(
        [b"ns"], b"t", {moqt.PARAM_RENDEZVOUS_TIMEOUT: encode_varint(3000)}
    )
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)

    received = server.receive_request_stream(4, _message_data(events[0]), "peer")

    assert [event.kind for event in received] == ["subscribe"]
    body = received[0].message
    assert body is not None
    assert body["parameters"] == {moqt.PARAM_RENDEZVOUS_TIMEOUT: encode_varint(3000)}
    assert moqt.decode_parameter(moqt.PARAM_RENDEZVOUS_TIMEOUT, encode_varint(3000)) == 3000


def test_unknown_mandatory_track_property_cancels_the_subscription() -> None:
    """未知の必須トラックプロパティを含む SUBSCRIBE_OK が購読の cancel になることを確認する。

    draft-ietf-moq-transport-23 §3.7 (Mandatory to Understand Track Properties): 未知の必須トラック
    プロパティを含む応答を受けた購読は cancel する。cancel は §6.4.2.3 (Request
    Cancellation and Rejection) のストリーム終端を含むため、受信方向を STOP_SENDING、
    送信方向を RESET_STREAM で打ち切る。セッションは閉じない。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")

    # 0x4000-0x7FFF の未知の型は必須トラックプロパティである
    ok = server.send_subscribe_ok(
        request_id, 1, {}, {moqt.MANDATORY_TRACK_PROPERTY_MIN + 1: b"\x01"}
    )
    cancel = client.receive_request_stream(4, _message_data(ok[0]), "local")

    assert [(event.kind, event.code) for event in cancel] == [
        ("stop_sending_request_stream", moqt.STREAM_CANCELLED),
        ("reset_request_stream", moqt.STREAM_CANCELLED),
        ("request_terminated", None),
    ]
    assert client.established is True
    subscription = client.subscription(request_id)
    assert subscription is not None
    assert subscription["state"] == "terminated"


def test_publish_done_finishes_the_publish_originated_request() -> None:
    """PUBLISH 起点の subscription で PUBLISH_DONE を受けた側が FIN を送ることを確認する。

    draft-ietf-moq-transport-23 §6.4.2.2 (Graceful Request Stream Closure): responder が
    応答とその後のメッセージを送り終えて FIN を送ると request は完了する。PUBLISH 起点の
    subscription では PUBLISH を受けた側が subscriber responder であり、PUBLISH_DONE の
    受信で送るべきメッセージが無くなるため、自側の送信方向を閉じる。
    """
    client, server = _setup()
    events = client.send_publish([b"ns"], b"t", 1, {}, {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    ok = server.send_request_ok(request_id, {}, {})
    client.receive_request_stream(4, _message_data(ok[0]), "local")

    # publisher (client) が PUBLISH_DONE を FIN とともに送る
    done = client.send_publish_done_for_subscription(
        request_id, moqt.PUBLISH_DONE_TRACK_ENDED, "ended"
    )
    assert [event.kind for event in done] == ["send_on_stream"]
    assert done[0].fin is True

    # subscriber (server) は PUBLISH_DONE を観測し、送信方向を閉じるイベントを受け取る
    received = server.receive_request_stream(4, _message_data(done[0]), "peer")

    assert [event.kind for event in received] == ["finish_request_stream", "publish_done"]


def test_request_update_uses_a_separate_request_id() -> None:
    """REQUEST_UPDATE が購読とは別の Request ID を消費することを確認する。

    REQUEST_UPDATE の wire Request ID は対象 request のものと一致しない。対象 request
    は同じ bidi stream 上で送ることで識別されるため、受信側はストリームに紐付けた
    Request ID で解決しなければならない
    (draft-ietf-moq-transport-23 §6.4.2.1 (Request ID) / §9.5 (REQUEST_UPDATE))。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    updates = client.send_request_update(request_id, {})
    assert [event.kind for event in updates] == ["send_on_stream"]

    kinds = [
        event.kind for event in server.receive_request_stream(4, _message_data(updates[0]), "peer")
    ]
    assert kinds == ["request_update"]


def test_object_properties_round_trip() -> None:
    """Object Properties の encode / decode が往復することを確認する。

    偶数型は varint、奇数型は長さ付きバイト列である
    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))。
    """
    properties = ObjectProperties()
    properties.add(PROP_PRIOR_GROUP_ID_GAP, 2)
    properties.add(PROP_PRIOR_OBJECT_ID_GAP, 7)
    properties.add(0x0D, b"\x01\x02\x03")
    properties.add(moqt.PROP_MSF_COMPRESSION, 1)

    encoded = properties.encode()
    decoded, consumed = ObjectProperties.decode(encoded)

    assert consumed == len(encoded)
    assert decoded == properties
    assert decoded.prior_group_id_gap == 2
    assert decoded.prior_object_id_gap == 7
    assert decoded.msf_compression == 1
    assert decoded.to_dict()[0x0D] == b"\x01\x02\x03"


def test_object_properties_accepts_a_grease_type_in_the_mandatory_range() -> None:
    """Object Properties が必須トラックプロパティの範囲に入る GREASE 値を受理することを確認する。

    draft-ietf-moq-transport-23 §16.8 (Properties) Table 15 は GREASE の Property Type
    (`0x7f * N + 0x9D`) を Scope Any として予約している。N = 128 の 0x401D から
    N = 256 の 0x7F9D までは §3.7 (Mandatory to Understand Track Properties) の
    0x4000-0x7FFF に入るが、
    GREASE 値は登録された必須トラックプロパティではないため、未知の Property として
    保持する (§13 (Grease) / §8.4 (Track and Object Properties))。
    """
    grease_type = 0x401D
    # GREASE 値は奇数型なので長さ付きバイト列で運ぶ
    entry = encode_varint(grease_type) + encode_varint(1) + b"\x01"
    encoded = encode_varint(len(entry)) + entry

    properties, consumed = ObjectProperties.decode(encoded)

    assert consumed == len(encoded)
    assert len(properties) == 1
    assert properties.items() == [(grease_type, b"\x01")]
    assert moqt.is_grease(grease_type) is True


def test_object_properties_rejects_a_mandatory_type_in_the_object_scope() -> None:
    """必須トラックプロパティの型を Object Properties で受信すると拒否することを確認する。

    draft-ietf-moq-transport-23 §3.7 (Mandatory to Understand Track Properties): 0x4000-0x7FFF の
    Mandatory Track Property は Track スコープだけに現れる。GREASE 値ではない
    0x4000 は Object Properties として受け取れない。
    """
    entry = encode_varint(0x4000) + encode_varint(1)
    encoded = encode_varint(len(entry)) + entry

    with pytest.raises(ValueError, match="mandatory property in object scope"):
        ObjectProperties.decode(encoded)


def test_object_properties_rejects_a_truncated_block() -> None:
    """切り詰めたプロパティブロックを decode が拒否することを確認する。

    宣言された Properties Length より後続が短い場合は `ValueError` になる。
    """
    properties = ObjectProperties()
    properties.add(PROP_PRIOR_GROUP_ID_GAP, 2)
    encoded = properties.encode()

    with pytest.raises(ValueError, match="unexpected end of buffer"):
        ObjectProperties.decode(encoded[:-1])


def test_object_properties_rejects_a_value_that_is_too_long() -> None:
    """65535 バイトを超える奇数型の値を encode が拒否することを確認する。

    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))
    """
    properties = ObjectProperties()
    properties.add(0x0D, b"\x00" * (2**16))

    with pytest.raises(ValueError, match="value length exceeds 65535"):
        properties.encode()


def test_object_properties_rejects_a_kvp_length_beyond_the_block() -> None:
    """KVP の宣言 Length が Properties ブロックの残りを超える場合に MALFORMED_KEY_VALUE で
    拒否することを確認する。

    Properties Length で切り出したブロックの内側で、値の宣言 Length が残りバイト数を
    超える場合は書式違反である
    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure) /
    §12.1 (Malformed Tracks))。
    """
    # 奇数型の Property 0x0D の宣言 Length を 5 にして、実データを 1 バイトだけ置く
    inner = encode_varint(0x0D) + encode_varint(5) + b"\x01"
    encoded = encode_varint(len(inner)) + inner

    with pytest.raises(ValueError, match="malformed key-value"):
        ObjectProperties.decode(encoded)


def test_track_properties_accessors() -> None:
    """Track Properties の型付きアクセサを確認する。"""
    properties = TrackProperties()
    properties.add(moqt.PROP_DEFAULT_PUBLISHER_PRIORITY, 200)
    properties.add(moqt.PROP_DEFAULT_PUBLISHER_GROUP_ORDER, 0x2)
    properties.add(moqt.PROP_DYNAMIC_GROUPS, 1)
    properties.add(moqt.PROP_MSF_COMPRESSION, 1)

    assert len(properties) == 4
    assert properties.default_publisher_priority == 200
    assert properties.default_publisher_group_order == 0x2
    assert properties.dynamic_groups == 1
    assert properties.msf_compression == 1
    assert properties.to_dict()[moqt.PROP_DYNAMIC_GROUPS] == 1
    assert properties.has_unknown_mandatory is False


def test_track_properties_detects_an_unknown_mandatory_property() -> None:
    """未知の必須 Track Property を検出することを確認する。

    必須の範囲は 0x4000-0x7FFF である
    (draft-ietf-moq-transport-23 §3.7 (Mandatory to Understand Track Properties))。
    """
    properties = TrackProperties()
    properties.add(MANDATORY_TRACK_PROPERTY_MIN, 1)

    assert properties.has_unknown_mandatory is True


def test_track_properties_round_trip() -> None:
    """Track Properties の encode / decode が往復することを確認する。

    Track Properties には長さプレフィックスが無く、encode 結果はセッションが運ぶ
    KVP 列そのものになる (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
    """
    properties = TrackProperties()
    properties.add(moqt.PROP_DEFAULT_PUBLISHER_PRIORITY, 200)
    properties.add(0x0D, b"\x01\x02\x03")
    properties.add(0x20, 5)

    encoded = properties.encode()
    decoded = TrackProperties.decode(encoded)

    assert decoded == properties
    assert decoded.encode() == encoded
    assert decoded.to_dict() == {
        moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 200,
        0x0D: b"\x01\x02\x03",
        0x20: 5,
    }
    # decode 後はワイヤ上の型番号の昇順で列挙される
    assert decoded.items() == [
        (0x0D, b"\x01\x02\x03"),
        (moqt.PROP_DEFAULT_PUBLISHER_PRIORITY, 200),
        (0x20, 5),
    ]


def test_track_properties_encode_of_an_empty_set_is_empty() -> None:
    """空の Track Properties が 0 バイトへエンコードされることを確認する。

    Track scope のプロパティは任意であり、省略時は長さプレフィックスも書かない
    (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
    """
    assert TrackProperties().encode() == b""
    assert len(TrackProperties.decode(b"")) == 0


def test_track_properties_rejects_a_duplicate_type() -> None:
    """同一の型番号を 2 度持つ Track Properties を encode が拒否することを確認する。

    型番号は delta encoding の差分 0 で表現され、受信側では重複として扱われる
    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))。
    """
    # draft-23 では既知の単一インスタンス Property の重複だけを拒否する。
    # 未知の型は複数インスタンスを許すため、既知の単一 Property で確認する
    # (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
    properties = TrackProperties()
    properties.add(moqt.PROP_DEFAULT_PUBLISHER_PRIORITY, 1)
    properties.add(moqt.PROP_DEFAULT_PUBLISHER_PRIORITY, 2)

    with pytest.raises(ValueError, match="duplicate"):
        properties.encode()


def test_track_properties_rejects_a_nested_immutable_properties() -> None:
    """入れ子の IMMUTABLE_PROPERTIES を decode が拒否することを確認する。

    (draft-ietf-moq-transport-23 §10.7 (Immutable Properties))
    """
    # 内側に 0x0B 自身を含む KVP 列を IMMUTABLE_PROPERTIES の値として組み立てる
    inner = encode_varint(moqt.PROP_IMMUTABLE_PROPERTIES) + encode_varint(0)
    encoded = encode_varint(moqt.PROP_IMMUTABLE_PROPERTIES) + encode_varint(len(inner)) + inner

    with pytest.raises(ValueError, match="nested IMMUTABLE_PROPERTIES"):
        TrackProperties.decode(encoded)


def test_track_properties_rejects_a_truncated_value() -> None:
    """宣言長が残りバイトを超える Track Properties を decode が拒否することを確認する。

    draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure): 受信側が Type を
    理解する場合、Length/Value が直列化と一致しなければ KEY_VALUE_FORMATTING_ERROR
    (0x6) でセッションを閉じる MUST。§16.8 (Properties) は未知 Type でも Length による
    skip が成立しないため、同じ分類になる。
    """
    properties = TrackProperties()
    properties.add(0x0D, b"\x01\x02\x03")

    with pytest.raises(ValueError, match="track property value length exceeds remaining buffer"):
        TrackProperties.decode(properties.encode()[:-1])


def test_track_properties_encode_rejects_a_type_value_parity_mismatch() -> None:
    """型番号と値の形式が食い違う Track Property を encode が拒否することを確認する。

    偶数型は varint、奇数型は長さ付きバイト列である
    (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
    """
    properties = TrackProperties()
    properties.add(0x20, b"\x01")

    with pytest.raises(ValueError, match="invalid parameter"):
        properties.encode()


def test_object_properties_iteration_matches_items() -> None:
    """`ObjectProperties` の列挙と `items()` が同じ列を返すことを確認する。"""
    properties = ObjectProperties()
    properties.add(PROP_PRIOR_GROUP_ID_GAP, 2)
    properties.add(0x0D, b"\x01\x02")

    assert list(properties) == [(PROP_PRIOR_GROUP_ID_GAP, 2), (0x0D, b"\x01\x02")]
    assert properties.items() == list(properties)
    assert list(iter(properties)) == list(properties)


def test_object_properties_iteration_uses_a_snapshot() -> None:
    """列挙の途中で追加しても列挙中の列が変わらないことを確認する。"""
    properties = ObjectProperties()
    properties.add(PROP_PRIOR_GROUP_ID_GAP, 2)
    iterator = iter(properties)

    properties.add(0x0D, b"\x01\x02")

    assert next(iterator) == (PROP_PRIOR_GROUP_ID_GAP, 2)
    with pytest.raises(StopIteration):
        next(iterator)


def test_object_properties_find_varint_returns_none_for_a_byte_value() -> None:
    """バイト列型の型番号を `find_varint` が引けないことを確認する。"""
    properties = ObjectProperties()
    properties.add(0x0D, b"\x01\x02")

    assert properties.find_varint(0x0D) is None
    assert properties.find_varint(PROP_PRIOR_GROUP_ID_GAP) is None


def test_track_properties_find_varint_reads_immutable_properties() -> None:
    """`find_varint` が IMMUTABLE_PROPERTIES の内側の値を引くことを確認する。

    draft-ietf-moq-transport-23 §10.7 (Immutable Properties) の「MUST search both」
    に従い、外側の値が優先される。
    """
    # 内側には 0x04 (偶数型) だけを置く
    inner = encode_varint(moqt.PROP_MAX_CACHE_DURATION) + encode_varint(9)
    properties = TrackProperties()
    properties.add(moqt.PROP_IMMUTABLE_PROPERTIES, inner)

    assert properties.find_varint(moqt.PROP_MAX_CACHE_DURATION) == 9

    # 外側に同じ型番号があれば外側の値が優先される
    properties.add(moqt.PROP_MAX_CACHE_DURATION, 3)

    assert properties.find_varint(moqt.PROP_MAX_CACHE_DURATION) == 3
    assert properties.find_varint(moqt.PROP_DYNAMIC_GROUPS) is None


def test_goaway() -> None:
    """GOAWAY の送受信を確認する。"""
    client, server = _setup()
    events = server.send_goaway(b"", 5000)
    kinds = [event.kind for event in client.receive_control(_event_data(events[0]))]
    assert "goaway" in kinds


def test_goaway_rejects_new_subscriptions_but_accepts_publish() -> None:
    """GOAWAY の送信後に publisher が拒否する request の範囲を確認する。

    draft-ietf-moq-transport-23 §9.2 (GOAWAY): "a publisher MAY reject new requests after
    sending a GOAWAY" の主語は publisher が応答する request 種別 (SUBSCRIBE / FETCH /
    TRACK_STATUS) である。自側が subscriber として受ける PUBLISH は拒否しない。
    """
    client, server = _setup()
    server.send_goaway(b"", 5000)

    # 自側が publisher として応答する SUBSCRIBE は REQUEST_ERROR (GOING_AWAY) + FIN で拒否する
    subscribe = client.send_subscribe([b"ns"], b"t", {})
    subscribe_request_id = _request_id(subscribe[0])
    client.register_local_request_stream(4, subscribe_request_id)
    events = server.receive_request_stream(4, _message_data(subscribe[0]), "peer")

    assert [event.kind for event in events] == ["subscribe", "send_on_stream"]
    rejection = events[1].message
    assert rejection is not None
    assert rejection["error_code"] == moqt.REQUEST_GOING_AWAY
    assert events[1].fin is True

    # 自側が subscriber として受ける PUBLISH は受理する
    publish = client.send_publish([b"ns"], b"t", 1, {}, {})
    publish_request_id = _request_id(publish[0])
    client.register_local_request_stream(8, publish_request_id)
    accepted = server.receive_request_stream(8, _message_data(publish[0]), "peer")

    assert [event.kind for event in accepted] == ["publish"]


def test_padding() -> None:
    """パディングの送信要求を確認する。"""
    client, _server = _setup()
    events = client.send_padding_stream(64)
    assert [event.kind for event in events] == ["send_padding_stream"]
    events = client.send_padding_datagram(32)
    assert [event.kind for event in events] == ["send_padding_datagram"]


# ─── 定数 ───────────────────────────────────────────────────


def test_session_termination_codes_are_drafted_values() -> None:
    """Session Termination のコードが draft の値と一致することを確認する。

    (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))
    """
    assert moqt.SESSION_NO_ERROR == 0x0
    assert moqt.SESSION_INTERNAL_ERROR == 0x1
    assert moqt.SESSION_UNAUTHORIZED == 0x2
    assert moqt.SESSION_PROTOCOL_VIOLATION == 0x3
    assert moqt.SESSION_INVALID_REQUEST_ID == 0x4
    assert moqt.SESSION_DUPLICATE_TRACK_ALIAS == 0x5
    assert moqt.SESSION_MALFORMED_KEY_VALUE == 0x6
    assert moqt.SESSION_INVALID_PATH == 0x8
    assert moqt.SESSION_MALFORMED_PATH == 0x9
    assert moqt.SESSION_GOAWAY_TIMEOUT == 0x10
    assert moqt.SESSION_CONTROL_MESSAGE_TIMEOUT == 0x11
    assert moqt.SESSION_DATA_STREAM_TIMEOUT == 0x12
    assert moqt.SESSION_TOO_MANY_REQUEST_UPDATES == 0x1B

    # 自側の判断で使うコードは wire の値域の外にある
    assert moqt.SESSION_LOCAL_FILTER_MISMATCH == 0xFFFF_FFFF_FFFF_FF01
    assert moqt.SESSION_LOCAL_DATAGRAM_TIMEOUT == 0xFFFF_FFFF_FFFF_FF02


def test_request_error_codes_are_drafted_values() -> None:
    """REQUEST_ERROR のコードが draft の値と一致することを確認する。

    (draft-ietf-moq-transport-23 §12.3 (REQUEST_ERROR Codes))
    """
    assert moqt.REQUEST_INTERNAL_ERROR == 0x0
    assert moqt.REQUEST_UNAUTHORIZED == 0x1
    assert moqt.REQUEST_TIMEOUT == 0x2
    assert moqt.REQUEST_NOT_SUPPORTED == 0x3
    assert moqt.REQUEST_MALFORMED_AUTH_TOKEN == 0x4
    assert moqt.REQUEST_EXPIRED_AUTH_TOKEN == 0x5
    assert moqt.REQUEST_GOING_AWAY == 0x6
    assert moqt.REQUEST_EXCESSIVE_LOAD == 0x9
    assert moqt.REQUEST_DOES_NOT_EXIST == 0x10
    assert moqt.REQUEST_INVALID_RANGE == 0x11
    assert moqt.REQUEST_MALFORMED_TRACK == 0x12
    assert moqt.REQUEST_UNINTERESTED == 0x20
    assert moqt.REQUEST_NAMESPACE_TOO_LARGE == 0x31
    assert moqt.REQUEST_UNSUPPORTED_EXTENSION == 0x33
    assert moqt.REQUEST_REDIRECT == 0x34
    assert moqt.REQUEST_CONFLICTING_FILTERS == 0x35
    assert moqt.REQUEST_INVALID_FILTER == 0x36


def test_publish_done_and_stream_codes_are_drafted_values() -> None:
    """PUBLISH_DONE と stream reset のコードが draft の値と一致することを確認する。

    (draft-ietf-moq-transport-23 §12.4 (PUBLISH_DONE Codes) /
     §12.5 (Stream Reset Codes))
    """
    assert moqt.PUBLISH_DONE_INTERNAL_ERROR == 0x0
    assert moqt.PUBLISH_DONE_UNAUTHORIZED == 0x1
    assert moqt.PUBLISH_DONE_TRACK_ENDED == 0x2
    assert moqt.PUBLISH_DONE_GOING_AWAY == 0x4
    assert moqt.PUBLISH_DONE_TOO_FAR_BEHIND == 0x5
    assert moqt.PUBLISH_DONE_EXPIRED == 0x6
    assert moqt.PUBLISH_DONE_UPDATE_FAILED == 0x8
    assert moqt.PUBLISH_DONE_EXCESSIVE_LOAD == 0x9
    assert moqt.PUBLISH_DONE_MALFORMED_TRACK == 0x12

    assert moqt.STREAM_INTERNAL_ERROR == 0x0
    assert moqt.STREAM_CANCELLED == 0x1
    assert moqt.STREAM_DELIVERY_TIMEOUT == 0x2
    assert moqt.STREAM_SESSION_CLOSED == 0x3
    assert moqt.STREAM_GOING_AWAY == 0x4
    assert moqt.STREAM_TOO_FAR_BEHIND == 0x5
    assert moqt.STREAM_EXPIRED_AUTH_TOKEN == 0x7
    assert moqt.STREAM_EXCESSIVE_LOAD == 0x9
    assert moqt.STREAM_MALFORMED_TRACK == 0x12


def test_setup_option_types_are_drafted_values() -> None:
    """SETUP オプションの型番号が draft の値と一致することを確認する。

    (draft-ietf-moq-transport-23 §9.1 (SETUP))
    """
    assert moqt.SETUP_OPTION_PATH == 0x01
    assert moqt.SETUP_OPTION_AUTHORIZATION_TOKEN == 0x03
    assert moqt.SETUP_OPTION_MAX_AUTH_TOKEN_CACHE_SIZE == 0x04
    assert moqt.SETUP_OPTION_AUTHORITY == 0x05
    assert moqt.SETUP_OPTION_MAX_FILTER_RANGES == 0x06
    assert moqt.SETUP_OPTION_MOQT_IMPLEMENTATION == 0x07
    assert moqt.SETUP_OPTION_MAX_REQUEST_UPDATES == 0x08


# ─── パラメータのデコード ───────────────────────────────────


def test_decode_parameter_reads_varint_values() -> None:
    """偶数型のパラメータを varint としてデコードすることを確認する。

    (draft-ietf-moq-transport-23 §9.19.7 (SUBSCRIBER PRIORITY Parameter))
    """
    assert moqt.decode_parameter(moqt.PARAM_SUBSCRIBER_PRIORITY, encode_varint(128)) == 128


def test_decode_parameter_reads_uint8_values() -> None:
    """uint8 で表現するパラメータを `int` としてデコードすることを確認する。

    PAUSED と GROUP_ORDER は uint8 である
    (draft-ietf-moq-transport-23 §9.19.18 (PAUSED Parameter))。
    """
    assert moqt.decode_parameter(moqt.PARAM_PAUSED, b"\x01") == 1


def test_decode_parameter_reads_a_location() -> None:
    """LARGEST_OBJECT を `(Group ID, Object ID)` としてデコードすることを確認する。

    (draft-ietf-moq-transport-23 §9.19.17 (LARGEST OBJECT Parameter))
    """
    value = encode_varint(3) + encode_varint(7)

    assert moqt.decode_parameter(moqt.PARAM_LARGEST_OBJECT, value) == (3, 7)


def test_decode_parameter_reads_a_track_namespace_prefix() -> None:
    """TRACK_NAMESPACE_PREFIX を namespace のフィールド列としてデコードすることを確認する。

    (draft-ietf-moq-transport-23 §9.19.20 (TRACK_NAMESPACE_PREFIX Parameter))
    """
    value = b"\x01\x02ns"

    assert moqt.decode_parameter(moqt.PARAM_TRACK_NAMESPACE_PREFIX, value) == [b"ns"]


def test_decode_parameter_rejects_a_malformed_value() -> None:
    """型に合わない値のバイト列を拒否することを確認する。"""
    with pytest.raises(ValueError, match="unexpected end of buffer"):
        moqt.decode_parameter(moqt.PARAM_LOCATION_FILTER, b"\xff")


# ─── MessageParameters の型付きアクセサ ─────────────────────


def test_message_parameters_reads_typed_values() -> None:
    """
    パラメータを draft の意味付けで読めることを確認する。

    LARGEST_OBJECT は (Group ID, Object ID)、PAUSED と GROUP_ORDER は uint8、
    OBJECT_DELIVERY_TIMEOUT と SUBGROUP_DELIVERY_TIMEOUT はミリ秒の vi64 である
    (draft-ietf-moq-transport-23 §9.19 (Control Message Parameters))。
    """
    parameters = MessageParameters(
        {
            moqt.PARAM_LARGEST_OBJECT: b"\x03\x07",
            moqt.PARAM_PAUSED: b"\x01",
            moqt.PARAM_GROUP_ORDER: b"\x01",
            moqt.PARAM_SUBSCRIBER_PRIORITY: encode_varint(128),
            moqt.PARAM_OBJECT_DELIVERY_TIMEOUT: encode_varint(1500),
            moqt.PARAM_SUBGROUP_DELIVERY_TIMEOUT: encode_varint(2500),
        }
    )

    assert parameters.largest_object == (3, 7)
    assert parameters.paused == 1
    assert parameters.group_order == 1
    assert parameters.subscriber_priority == 128
    assert parameters.object_delivery_timeout == 1500
    assert parameters.subgroup_delivery_timeout == 2500
    assert len(parameters) == 6


def test_message_parameters_reports_absent_values_as_none() -> None:
    """パラメータを持たない集合では型付きアクセサが `None` を返すことを確認する。"""
    parameters = MessageParameters()

    assert parameters.largest_object is None
    assert parameters.paused is None
    assert parameters.expires is None
    assert parameters.has_expires is False
    assert parameters.group_order is None
    assert parameters.object_delivery_timeout is None
    assert parameters.subgroup_delivery_timeout is None
    assert parameters.location_filter_typed is None
    assert parameters.fill_parameters is None
    assert parameters.track_namespace_prefix is None
    assert len(parameters) == 0


def test_message_parameters_distinguishes_expires_zero() -> None:
    """
    EXPIRES=0 を「パラメータが無い」と区別できることを確認する。

    draft-ietf-moq-transport-23 §9.19.16 (EXPIRES Parameter): EXPIRES が 0 または
    不在なら subscription は expire しない。`expires` はどちらも `None` にするため、
    0 が指定されたことは `has_expires` で判定する。
    """
    parameters = MessageParameters({moqt.PARAM_EXPIRES: b"\x00"})

    assert parameters.has_expires is True
    assert parameters.expires is None


def test_message_parameters_round_trips_the_encoded_dictionary() -> None:
    """
    エンコード済みバイト列の辞書と相互に変換できることを確認する。

    辞書の形式は `Event.parameters` / `Message.parameters` が返すものと同じである。
    """
    encoded = {
        moqt.PARAM_LARGEST_OBJECT: b"\x03\x07",
        moqt.PARAM_PAUSED: b"\x01",
        moqt.PARAM_LOCATION_FILTER: b"\x02\x05\x09",
        moqt.PARAM_TRACK_NAMESPACE_PREFIX: b"\x02\x01a\x01b",
        moqt.PARAM_AUTHORIZATION_TOKEN: [b"\x05\x03\x01tok"],
    }

    parameters = MessageParameters(encoded)

    assert parameters.largest_object == (3, 7)
    assert parameters.paused == 1
    assert parameters.track_namespace_prefix == [b"a", b"b"]
    assert parameters.authorization_tokens() == [
        {"kind": "use_value", "token_type": 1, "token_value": b"tok"}
    ]
    assert parameters.to_dict() == encoded
    assert MessageParameters(parameters.to_dict()) == parameters


def test_send_accepts_the_encoded_parameter_dictionary() -> None:
    """
    `MessageParameters.to_dict()` の辞書をそのまま送信経路へ渡せることを確認する。

    パラメータの値は `Event.parameters` / `Message.parameters` が返すものと同じ
    「長さプレフィックスを含むエンコード済みバイト列」である。受信側は同じ値として
    解釈しなければならない (draft-ietf-moq-transport-23 §8.3
    (Key-Value-Pair Structure))。
    """
    # Range Filter は peer が SETUP で MAX_FILTER_RANGES を宣言している場合だけ送れる
    # (draft-ietf-moq-transport-23 §9.1.6 (MAX FILTER RANGES))
    client = Session.client("c")
    server = Session.server("s", {moqt.SETUP_OPTION_MAX_FILTER_RANGES: 8})
    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)
    client.receive_control(server_setup)

    # Range Filter の本体は `SetID (8 bits) | Start Delta (vi64) | End Delta (vi64)` である
    # (draft-ietf-moq-transport-23 §3.3.2 (Range Filters))
    range_filter_body = bytes([0]) + encode_varint(10) + encode_varint(0)
    parameters = MessageParameters(
        {
            moqt.PARAM_LOCATION_FILTER: LocationFilter(
                "absolute_start", start_group=9, start_object=0
            ),
            moqt.PARAM_OBJECTID_FILTER: encode_varint(len(range_filter_body)) + range_filter_body,
            moqt.PARAM_PAUSED: 1,
        }
    )

    # 型付きの値から作った辞書をそのまま送る
    events = client.send_subscribe([b"ns"], b"t", parameters.to_dict())
    assert [event.kind for event in events] == ["send_request"]

    # 受信側では同じパラメータとして解釈される
    received = server.receive_request_stream(4, _message_data(events[0]), "peer")
    subscribe = [event for event in received if event.kind == "subscribe"]
    assert len(subscribe) == 1
    assert subscribe[0].message is not None
    round_tripped = MessageParameters(subscribe[0].message["parameters"])
    assert round_tripped.to_dict() == parameters.to_dict()
    assert round_tripped.location_filter_typed == LocationFilter(
        "absolute_start", start_group=9, start_object=0
    )
    assert round_tripped.paused == 1
    assert round_tripped.range_filters(moqt.PARAM_OBJECTID_FILTER) == [range_filter_body]


def test_send_accepts_the_parameters_of_a_received_message() -> None:
    """
    受信したメッセージのパラメータをそのまま送信経路へ渡せることを確認する。

    受信側が返す辞書と送信側が取る辞書は同じ形式であり、受け取った購読条件を
    そのまま別のセッションの購読へ引き継げる。
    """
    client, server = _setup()
    parameters = {
        moqt.PARAM_LOCATION_FILTER: LocationFilter("relative_group", start_group=2),
        moqt.PARAM_PAUSED: 1,
        moqt.PARAM_SUBSCRIBER_PRIORITY: 10,
    }
    events = client.send_subscribe([b"ns"], b"t", parameters)
    received = server.receive_request_stream(4, _message_data(events[0]), "peer")
    subscribe = [event for event in received if event.kind == "subscribe"]
    assert subscribe[0].message is not None
    received_parameters = subscribe[0].message["parameters"]

    # 受信した辞書をそのまま別のセッションの購読へ渡す
    client2, server2 = _setup()
    events2 = client2.send_subscribe([b"ns"], b"t", received_parameters)
    received2 = server2.receive_request_stream(4, _message_data(events2[0]), "peer")
    subscribe2 = [event for event in received2 if event.kind == "subscribe"]
    assert subscribe2[0].message is not None
    assert subscribe2[0].message["parameters"] == received_parameters
    round_tripped = MessageParameters(subscribe2[0].message["parameters"])
    assert round_tripped.location_filter_typed == LocationFilter("relative_group", start_group=2)
    assert round_tripped.paused == 1
    assert round_tripped.subscriber_priority == 10


def test_send_accepts_a_location_filter_body() -> None:
    """
    LOCATION_FILTER は Length を持たないため、フィルタ本体をそのまま値に渡せることを
    確認する。

    `LocationFilter.encode` が返すのは Location Filter Type を含む値そのものである
    (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))。
    """
    client, _server = _setup()

    events = client.send_subscribe(
        [b"ns"], b"t", {moqt.PARAM_LOCATION_FILTER: LocationFilter("next_object").encode()}
    )

    assert [event.kind for event in events] == ["send_request"]


def test_send_rejects_a_range_filter_body_without_a_length_prefix() -> None:
    """
    長さプレフィックスを持たない Range Filter 本体を送信経路が拒否することを確認する。

    Range Filter の値は先頭の vi64 が値本体の長さである。フィルタ本体だけを渡すと
    長さが合わないため、黙って別のフィルタとして解釈しないよう拒否する
    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))。
    """
    client, _server = _setup()

    with pytest.raises(ValueError, match="requires an encoded value"):
        client.send_subscribe(
            [b"ns"], b"t", {moqt.PARAM_OBJECTID_FILTER: bytes([0]) + encode_varint(10)}
        )


def test_message_parameters_accepts_typed_values() -> None:
    """型ごとの Python 表現からも構築できることを確認する。"""
    parameters = MessageParameters(
        {
            moqt.PARAM_LARGEST_OBJECT: (3, 7),
            moqt.PARAM_FILL_PARAMETERS: {moqt.PARAM_FILL_TIMEOUT: 1000},
            moqt.PARAM_AUTHORIZATION_TOKEN: [(1, b"tok")],
        }
    )

    assert parameters.largest_object == (3, 7)
    assert parameters.fill_parameters is not None
    assert parameters.fill_parameters.fill_timeout == 1000
    assert parameters.authorization_tokens() == [
        {"kind": "use_value", "token_type": 1, "token_value": b"tok"}
    ]
    # エンコード済みの辞書へ戻して構築し直しても同じ内容になる
    assert MessageParameters(parameters.to_dict()) == parameters


def test_authorization_token_round_trips_all_kinds() -> None:
    """
    AUTHORIZATION_TOKEN の 4 種すべてを辞書として往復できることを確認する。

    種別は draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression) の
    DELETE / REGISTER / USE_ALIAS / USE_VALUE である。辞書のキーは種別ごとに異なり、
    DELETE と USE_ALIAS は `alias`、REGISTER は `alias` / `token_type` / `token_value`、
    USE_VALUE は `token_type` / `token_value` を持つ。
    """
    tokens = [
        {"kind": "delete", "alias": 9},
        {"kind": "register", "alias": 3, "token_type": 1, "token_value": b"registered"},
        {"kind": "use_alias", "alias": 3},
        {"kind": "use_value", "token_type": 2, "token_value": b"value"},
    ]
    parameters = MessageParameters({moqt.PARAM_AUTHORIZATION_TOKEN: tokens})

    # 送った 4 種が同じ辞書として復元される
    assert parameters.authorization_tokens() == tokens

    # エンコード済みの辞書へ戻して構築し直しても 4 種すべてが保たれる
    round_tripped = MessageParameters(parameters.to_dict())

    assert round_tripped == parameters
    assert round_tripped.authorization_tokens() == tokens


def test_decode_parameter_restores_an_authorization_token_alias() -> None:
    """
    受信した AUTHORIZATION_TOKEN から alias を復元できることを確認する。

    REGISTER の Token 構造は `Token Alias Type | Token Alias | Token Type | Token Value`
    であり、パラメータの値は長さ付きバイト列である
    (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
    辞書から alias を落とすと peer が登録内容を追跡できなくなる。
    """
    # Token Alias Type = 0x01 (REGISTER)、Token Alias = 7、Token Type = 1
    token = encode_varint(0x01) + encode_varint(7) + encode_varint(1) + b"registered"
    raw = encode_varint(len(token)) + token

    assert moqt.decode_parameter(moqt.PARAM_AUTHORIZATION_TOKEN, raw) == {
        "kind": "register",
        "alias": 7,
        "token_type": 1,
        "token_value": b"registered",
    }

    # USE_ALIAS は alias だけを持ち、token_type / token_value を持たない
    alias = encode_varint(0x02) + encode_varint(7)
    raw = encode_varint(len(alias)) + alias

    assert moqt.decode_parameter(moqt.PARAM_AUTHORIZATION_TOKEN, raw) == {
        "kind": "use_alias",
        "alias": 7,
    }


def test_message_parameters_rejects_raw_filter_bytes() -> None:
    """
    長さプレフィックスを持たない Range Filter のバイト列を拒否することを確認する。

    Range Filter の値は先頭の vi64 が値本体の長さである。フィルタ本体だけを渡すと
    長さが合わないため、取り違えを黙って別の値として解釈しないよう拒否する
    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))。
    LOCATION_FILTER は Type-prefixed であり、フィルタ本体をそのまま値に渡せる。
    このとき値域全体が 1 つのフィルタとして解釈できなければならない
    (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))。
    """
    # LOCATION_FILTER は `LocationFilter.encode` の結果をそのまま値に使える
    parameters = MessageParameters(
        {moqt.PARAM_LOCATION_FILTER: LocationFilter("next_object").encode()}
    )

    assert parameters.location_filter_typed == LocationFilter("next_object")

    # 値域全体が 1 つのフィルタでなければならない (余剰バイトは拒否する)
    with pytest.raises(ValueError, match="LOCATION_FILTER has trailing bytes"):
        MessageParameters({moqt.PARAM_LOCATION_FILTER: b"\x05\x00"})

    with pytest.raises(ValueError, match="invalid parameter encoding"):
        MessageParameters({moqt.PARAM_LOCATION_FILTER: b"\x06"})

    with pytest.raises(ValueError, match="requires an encoded value"):
        MessageParameters({moqt.PARAM_SUBGROUP_FILTER: b"\x00\x01\x64\x00"})


def test_message_parameters_rejects_an_unknown_parameter_type() -> None:
    """
    未知の型番号のパラメータを拒否することを確認する。

    draft-ietf-moq-transport-23 §9.19 (Control Message Parameters) は既知の型だけを
    定めるため、未知の型は PROTOCOL_VIOLATION になる。
    """
    with pytest.raises(ValueError, match="invalid parameter encoding"):
        MessageParameters({0x3FFF: b"\x01"})


def test_message_parameters_reads_a_typed_location_filter() -> None:
    """
    LOCATION_FILTER を型付きで読み出せることを確認する。

    wire 形式は先頭の Location Filter Type が後続の vi64 フィールドを定め、
    Length を持たない (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))。
    """
    parameters = MessageParameters(
        {
            moqt.PARAM_LOCATION_FILTER: LocationFilter(
                "absolute_range", start_group=5, start_object=9, end_group_delta=2
            )
        }
    )

    assert parameters.location_filter_typed == LocationFilter(
        "absolute_range", start_group=5, start_object=9, end_group_delta=2
    )
    assert parameters.location_filter_typed is not None
    assert parameters.location_filter_typed.kind == "absolute_range"
    # `location_filter` は Location Filter Type を含む値そのものを返す
    assert parameters.location_filter == b"\x03\x05\x09\x02"
    assert LocationFilter.decode(parameters.location_filter) == parameters.location_filter_typed
    # 辞書の値も同じバイト列になる (LOCATION_FILTER は Length を持たない)
    assert parameters.to_dict()[moqt.PARAM_LOCATION_FILTER] == b"\x03\x05\x09\x02"


def test_message_parameters_reports_a_location_filter_update() -> None:
    """
    REQUEST_UPDATE の LOCATION_FILTER の 3 状態を区別できることを確認する。

    draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter): Location Filter
    Type 0x00 (no filter) はフィルタの削除を表し、パラメータの省略 (値の変更なし) と
    区別する。
    """
    unchanged = MessageParameters()
    removed = MessageParameters({moqt.PARAM_LOCATION_FILTER: b"\x00"})
    replaced = MessageParameters({moqt.PARAM_LOCATION_FILTER: LocationFilter("next_object")})

    assert unchanged.location_filter_update.kind == "unchanged"
    assert unchanged.location_filter_update.filter is None
    assert removed.location_filter_update.kind == "removed"
    assert removed.location_filter_typed is None
    # フィルタなしも値を持つため、削除指示はバイト列として読める
    assert removed.location_filter == b"\x00"
    assert replaced.location_filter_update.kind == "set"
    assert replaced.location_filter_update.filter == LocationFilter("next_object")


def test_message_parameters_reads_nested_fill_parameters() -> None:
    """
    FILL_PARAMETERS の内側のパラメータを型付きで読めることを確認する。

    内側は外側とは別のパラメータスコープである
    (draft-ietf-moq-transport-23 §9.19.15 (FILL PARAMETERS Parameter))。
    """
    parameters = MessageParameters({moqt.PARAM_FILL_PARAMETERS: {moqt.PARAM_FILL_TIMEOUT: 1000}})

    assert parameters.fill_parameters is not None
    assert parameters.fill_parameters.fill_timeout == 1000
    assert parameters.fill_parameters.paused is None


def test_message_parameters_sets_largest_object() -> None:
    """LARGEST_OBJECT を設定でき、既存の値が置き換わることを確認する。"""
    parameters = MessageParameters()

    parameters.set_largest_object(3, 7)

    assert parameters.largest_object == (3, 7)
    assert len(parameters) == 1

    parameters.set_largest_object(4, 8)

    assert parameters.largest_object == (4, 8)
    assert len(parameters) == 1


@pytest.mark.parametrize(
    ("kind", "fields", "encoded"),
    [
        ("none", {}, b"\x00"),
        ("relative_group", {"start_group": 2}, b"\x01\x02"),
        ("next_object", {}, b"\x05"),
        ("absolute_start", {"start_group": 5, "start_object": 9}, b"\x02\x05\x09"),
        (
            "absolute_range",
            {"start_group": 5, "start_object": 9, "end_group_delta": 2},
            b"\x03\x05\x09\x02",
        ),
        (
            "absolute_range_with_end",
            {"start_group": 5, "start_object": 9, "end_group_delta": 2, "end_object": 4},
            b"\x04\x05\x09\x02\x04",
        ),
    ],
    ids=[
        "none",
        "relative-group",
        "next-object",
        "absolute-start",
        "absolute-range",
        "absolute-range-with-end",
    ],
)
def test_location_filter_round_trips_through_bytes(
    kind: str,
    fields: dict[str, int],
    encoded: bytes,
) -> None:
    """
    LOCATION_FILTER が wire 形式のバイト列と往復することを確認する。

    先頭の Location Filter Type が後続フィールドを定める
    (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))。
    """
    location_filter = LocationFilter(kind, **fields)

    assert location_filter.kind == kind
    assert location_filter.encode() == encoded
    assert LocationFilter.decode(encoded) == location_filter


def test_location_filter_reports_its_fields() -> None:
    """LOCATION_FILTER が種別ごとのフィールドを返すことを確認する。"""
    location_filter = LocationFilter(
        "absolute_range_with_end", start_group=5, start_object=9, end_group_delta=2, end_object=4
    )

    assert location_filter.start_group == 5
    assert location_filter.start_object == 9
    assert location_filter.end_group_delta == 2
    assert location_filter.end_object == 4

    # 種別が持たないフィールドは `None` になる
    relative = LocationFilter("relative_group", start_group=2)

    assert relative.start_group == 2
    assert relative.start_object is None
    assert relative.end_group_delta is None
    assert relative.end_object is None

    none = LocationFilter("none")

    assert none.kind == "none"
    assert none.start_group is None
    assert none.start_object is None
    assert none.end_group_delta is None
    assert none.end_object is None


def test_location_filter_keeps_an_absolute_start_of_zero() -> None:
    """
    Start が両方 0 の absolute_start と next_object が別の符号化で区別されることを
    確認する。

    Type 0x02 (absolute_start) と Type 0x05 (next_object) は別の値である
    (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))。
    """
    location_filter = LocationFilter("absolute_start", start_group=0, start_object=0)

    assert LocationFilter.decode(location_filter.encode()) == location_filter
    assert LocationFilter.decode(location_filter.encode()) != LocationFilter("next_object")


@pytest.mark.parametrize(
    ("kind", "fields", "expected"),
    [
        ("relative_group", {}, "requires start_group"),
        ("relative_group", {"start_group": 1, "start_object": 2}, "does not take start_object"),
        ("next_object", {"start_group": 1}, "does not take start_group"),
        ("absolute_start", {"start_group": 1}, "requires start_object"),
        ("absolute_range", {"start_group": 1, "start_object": 2}, "requires end_group_delta"),
        (
            "absolute_range_with_end",
            {"start_group": 1, "start_object": 2, "end_group_delta": 3},
            "requires end_object",
        ),
        ("bogus", {}, "unknown LOCATION_FILTER kind"),
    ],
    ids=[
        "relative-group-without-start-group",
        "relative-group-with-start-object",
        "next-object-with-start-group",
        "absolute-start-without-start-object",
        "absolute-range-without-end-group-delta",
        "absolute-range-with-end-without-end-object",
        "unknown-kind",
    ],
)
def test_location_filter_rejects_mismatched_fields(
    kind: str,
    fields: dict[str, int],
    expected: str,
) -> None:
    """種別とフィールドの組み合わせが合わない LOCATION_FILTER を拒否することを確認する。"""
    with pytest.raises(ValueError, match=expected):
        LocationFilter(kind, **fields)


def test_location_filter_rejects_a_malformed_value() -> None:
    """
    未知の Location Filter Type と余剰バイトを拒否することを確認する。

    (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))
    """
    with pytest.raises(ValueError, match="invalid parameter encoding"):
        LocationFilter.decode(b"\x06")

    with pytest.raises(ValueError, match="LOCATION_FILTER has trailing bytes"):
        LocationFilter.decode(b"\x01\x01\x01")


# ─── セッションの状態 ───────────────────────────────────────


def test_session_reports_role_and_state() -> None:
    """Session が role と状態を報告することを確認する。"""
    client = Session.client("c")
    server = Session.server("s")

    assert client.role() == "client"
    assert server.role() == "server"
    assert client.established is False

    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)

    # 自側の SETUP を送っただけでは確立しない
    assert client.state() == "local_setup_sent"

    client.receive_control(server_setup)

    assert client.established is True
    assert client.state() == "established"


def test_session_reports_the_last_error() -> None:
    """`last_error` が初期状態では空であることを確認する。

    状態機械がセッションを閉じる理由を通知したときにだけ値が入る診断用の値である。
    """
    client, _server = _setup()

    assert client.last_error is None


def test_recv_session_closed_reports_a_peer_closed_event() -> None:
    """
    peer 起点のセッション終了を `peer_closed` イベントとして観測できることを確認する。

    transport が観測した終了コードと理由を状態機械へ渡すと、自側の `close` と区別した
    `peer_closed` イベントが発行され、セッションは `closed` になる
    (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    """
    client, _server = _setup()

    events = client.recv_session_closed(0x10, "peer is going away")

    assert [(event.kind, event.code, event.reason) for event in events] == [
        ("peer_closed", 0x10, "peer is going away")
    ]
    assert client.state() == "closed"
    assert client.established is False
    assert client.last_error is not None
    assert "peer is going away" in client.last_error


def test_recv_session_closed_is_ignored_after_the_session_closed() -> None:
    """
    既に終了したセッションへの peer 起点の終了通知を無視することを確認する。

    自側の `close` で `close` イベントを発行済みの場合、後から届いた transport の終了は
    状態を変えない。
    """
    client, _server = _setup()
    assert [event.kind for event in client.close(0, "done")] == ["close"]

    assert client.recv_session_closed(0x10, "late peer close") == []
    assert client.state() == "closed"


def test_close_carries_an_arbitrary_reason() -> None:
    """
    `close` の理由に任意の文字列を渡せることを確認する。

    状態機械の終了理由は transport へ渡せる任意の文字列であり、既知の文言に
    置き換えられない。
    """
    client, _server = _setup()

    events = client.close(0x1, "custom reason")

    assert [(event.kind, event.code, event.reason) for event in events] == [
        ("close", 0x1, "custom reason")
    ]


def test_normalize_session_termination_code_classifies_transport_codes() -> None:
    """
    transport 由来の終了コードを既知の値として分類できることを確認する。

    既知のコードはそのまま返り、未知のコード (greasing 値) は
    `SESSION_INTERNAL_ERROR` になる (draft-ietf-moq-transport-23 §13 (Grease))。
    """
    assert moqt.normalize_session_termination_code(moqt.SESSION_NO_ERROR) == moqt.SESSION_NO_ERROR
    assert (
        moqt.normalize_session_termination_code(moqt.SESSION_PROTOCOL_VIOLATION)
        == moqt.SESSION_PROTOCOL_VIOLATION
    )
    assert moqt.normalize_session_termination_code(0x12345) == moqt.SESSION_INTERNAL_ERROR


def test_next_local_request_id_requires_an_established_session() -> None:
    """SETUP が終わるまで `next_local_request_id` が失敗することを確認する。"""
    client = Session.client("c")

    with pytest.raises(RuntimeError, match="established"):
        client.next_local_request_id()


def test_next_local_request_id_advances() -> None:
    """`next_local_request_id` が request の送信で進むことを確認する。"""
    client, _server = _setup()
    first = client.next_local_request_id()
    client.send_subscribe([b"ns"], b"t", {})

    assert client.next_local_request_id() > first


def test_subscription_cleanup_ready_is_false_while_established() -> None:
    """購読が確立している間は cleanup できないことを確認する。

    cleanup できるのは Terminated 状態になった後である
    (draft-ietf-moq-transport-23 §3.1.2 (Subscription State Management))。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    assert client.subscription_cleanup_ready(request_id) is False
    assert client.subscription_cleanup_ready(9999) is None


# ─── GREASE ─────────────────────────────────────────────────


def test_grease_constants_are_drafted_values() -> None:
    """GREASE の定数が draft の値と一致することを確認する。

    (draft-ietf-moq-transport-23 §13 (Grease))
    """
    assert moqt.GREASE_BASE == 0x9D
    assert moqt.GREASE_INTERVAL == 0x7F
    assert moqt.GREASE_MAX == 0x3FFF_FFFF_FFFF_FFDE


def test_grease_generate_uses_the_drafted_formula() -> None:
    """`generate` が乱数源から `0x7F * N + 0x9D` を作ることを確認する。

    乱数源は `stop` を受け取る呼び出し可能オブジェクトである。渡した N が
    そのまま使われることを、決定的な乱数源で確認する。
    """
    assert moqt.generate(lambda _stop: 0) == moqt.GREASE_BASE
    assert moqt.generate(lambda _stop: 1) == moqt.GREASE_INTERVAL + moqt.GREASE_BASE
    assert moqt.generate(lambda _stop: 42) == moqt.GREASE_INTERVAL * 42 + moqt.GREASE_BASE


def test_grease_generate_requests_the_whole_representable_range() -> None:
    """`generate` が乱数源へ渡す上限を確認する。

    `GREASE_MAX` を超えない最大の N は `(GREASE_MAX - GREASE_BASE) // GREASE_INTERVAL`
    である。`stop` は開区間の上限なので 1 を足した値が渡る。
    """
    drawn: list[int] = []

    def source(stop: int) -> int:
        # 乱数源が受け取った上限を記録してから 0 を返す
        drawn.append(stop)
        return 0

    moqt.generate(source)

    assert drawn == [(moqt.GREASE_MAX - moqt.GREASE_BASE) // moqt.GREASE_INTERVAL + 1]


def test_grease_generate_uses_the_largest_sequence() -> None:
    """乱数源が上限いっぱいの N を返したときに `GREASE_MAX` ちょうどが生成されることを確認する。

    `GREASE_MAX` 自身が値の並びに乗るため、これが生成できる最大の GREASE 値になる。
    """
    upper = (moqt.GREASE_MAX - moqt.GREASE_BASE) // moqt.GREASE_INTERVAL
    value = moqt.generate(lambda stop: stop - 1)

    assert value == moqt.GREASE_INTERVAL * upper + moqt.GREASE_BASE
    assert value == moqt.GREASE_MAX
    assert moqt.is_grease(value) is True


def test_grease_is_grease_accepts_generated_values() -> None:
    """`is_grease` が `generate` の作った値を GREASE と判定することを確認する。"""
    # N を順に変えて、いずれも GREASE と判定されることを確認する
    for n in [0, 1, 2, 41, 100, (moqt.GREASE_MAX - moqt.GREASE_BASE) // moqt.GREASE_INTERVAL]:
        assert moqt.is_grease(moqt.generate(lambda _stop, n=n: n)) is True


def test_grease_is_grease_accepts_a_pattern_match_above_the_upper_bound() -> None:
    """上限を超えても値の並びに合致すれば GREASE と判定されることを確認する。

    受信側は将来 draft の上限が広がった場合にも未知値として無視できる必要がある。
    """
    assert moqt.is_grease(moqt.GREASE_MAX + moqt.GREASE_INTERVAL) is True


def test_grease_is_grease_rejects_values_outside_the_pattern() -> None:
    """値の並びから外れた値を GREASE と判定しないことを確認する。"""
    # 基数より小さい値は GREASE になり得ない
    assert moqt.is_grease(0) is False
    assert moqt.is_grease(moqt.GREASE_BASE - 1) is False
    # 間隔から 1 だけずれた値も GREASE ではない
    assert moqt.is_grease(moqt.GREASE_BASE + 1) is False
    assert moqt.is_grease(moqt.GREASE_BASE + moqt.GREASE_INTERVAL - 1) is False
    assert moqt.is_grease(moqt.GREASE_MAX - 1) is False


def test_grease_generate_rejects_an_out_of_range_sequence() -> None:
    """範囲外の N を返す乱数源を `generate` が拒否することを確認する。

    乱数源の契約は `[0, stop)` の整数を返すことである。契約を破る値を黙って
    丸めずエラーにする。
    """
    with pytest.raises(ValueError, match="exceeds"):
        moqt.generate(lambda stop: stop)


def test_grease_generate_rejects_a_non_integer_sequence() -> None:
    """整数として読めない値を返す乱数源を `generate` が拒否することを確認する。

    `moqt.moqt.generate` の型は `(int) -> int` の呼び出し可能オブジェクトを要求するため、
    契約違反の乱数源は拡張モジュールの関数へ直接渡して検査する。
    """
    with pytest.raises(ValueError, match="must return an int"):
        _native.generate(lambda _stop: "0")


def test_grease_generate_uses_the_standard_random_by_default() -> None:
    """乱数源を省略した場合は標準ライブラリの乱数で生成することを確認する。"""
    values = {moqt.generate() for _ in range(8)}

    assert all(moqt.is_grease(value) for value in values)
    assert all(value <= moqt.GREASE_MAX for value in values)
    # 毎回同じ値では乱数源として機能していない
    assert len(values) > 1


# ─── セッション状態の照会 ───────────────────────────────────


def test_received_datagram_reports_the_publisher_priority() -> None:
    """受信したデータグラムの Publisher Priority がイベントに載ることを確認する。

    DEFAULT_PRIORITY bit が立っていないデータグラムは優先度を明示しており、その値が
    イベントに入る。bit が立っているデータグラムは購読を確立した制御メッセージの
    優先度を継承するため `None` になる
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    # 優先度 10 を明示したデータグラム
    events = client.receive_datagram(_object_datagram(1, 1, 0, b"explicit", 10))
    objects = [event for event in events if event.kind == "object"]
    assert len(objects) == 1
    assert objects[0].publisher_priority == 10
    assert objects[0].group_id == 1
    assert objects[0].object_id == 0
    assert objects[0].track_alias == 1
    # データグラムは subgroup ヘッダを持たない
    assert objects[0].subgroup_id is None
    assert objects[0].stream_id is None

    # DEFAULT_PRIORITY bit が立っているデータグラム
    events = client.receive_datagram(_object_datagram(1, 1, 1, b"default", None))
    objects = [event for event in events if event.kind == "object"]
    assert len(objects) == 1
    assert objects[0].publisher_priority is None


def test_session_state_accessors_report_peer_declared_values() -> None:
    """peer が宣言した値とセッションのタイムアウト設定を照会できることを確認する。

    SETUP で受け取った値はキャッシュせず、状態機械から都度取得する
    (draft-ietf-moq-transport-23 §9.1.3 (MAX_AUTH_TOKEN_CACHE_SIZE))。
    """
    client = Session.client("c", {moqt.SETUP_OPTION_MAX_AUTH_TOKEN_CACHE_SIZE: 4096})
    server = Session.server("s")
    client_setup = client.start()
    server_setup = server.start()
    server.receive_control(client_setup)
    client.receive_control(server_setup)

    # client から見た peer の宣言値。server は宣言していないため 0 になる
    assert client.peer_max_auth_token_cache_size == 0
    # server から見た peer の宣言値
    assert server.peer_max_auth_token_cache_size == 4096

    # 期限は既定では無効であり、設定した値がそのまま読める
    assert client.control_message_timeout_ms is None
    assert client.data_stream_timeout_ms is None
    client.set_control_message_timeout_ms(1500)
    client.set_data_stream_timeout_ms(2500)
    assert client.control_message_timeout_ms == 1500
    assert client.data_stream_timeout_ms == 2500

    # alias の保持期間は既定値を持ち、変更した値がそのまま読める
    assert client.peer_alias_retention_ms == moqt.DEFAULT_PEER_ALIAS_RETENTION_MS
    client.set_peer_alias_retention_ms(1000)
    assert client.peer_alias_retention_ms == 1000


def test_subscription_state_accessors_report_the_subscription() -> None:
    """subscription の状態を Request ID から照会できることを確認する。

    一覧は Request ID をキーにした辞書であり、保持していない Request ID は `None` に
    なる。publisher 側と subscriber 側で `my_role` が入れ替わる。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    entry = client.subscription(request_id)
    assert entry is not None
    assert entry["request_id"] == request_id
    assert entry["track_alias"] == 1
    assert entry["namespace"] == [b"ns"]
    assert entry["track_name"] == b"t"
    assert entry["state"] == "established"
    assert entry["my_role"] == "subscriber"
    assert entry["initiator"] == "subscriber"
    # PAUSED パラメータを省略した場合は送る側の既定値 0 (停止しない) になる
    # (draft-ietf-moq-transport-23 §9.19.18 (PAUSED Parameter))
    assert entry["paused"] is False
    assert entry["subscriber_priority"] is None
    assert entry["group_order"] is None
    assert entry["largest_location"] is None
    assert entry["largest_received_location"] is None

    # 一覧は Request ID をキーにして同じ内容を返す
    assert client.subscriptions() == {request_id: entry}
    # 保持していない Request ID は取得できない
    assert client.subscription(request_id + 100) is None

    # 同じ subscription が publisher 側からは publisher として見える
    publisher_entry = server.subscription(request_id)
    assert publisher_entry is not None
    assert publisher_entry["my_role"] == "publisher"
    assert publisher_entry["initiator"] == "subscriber"


def test_subscription_state_accessor_reports_a_pending_subscription() -> None:
    """SUBSCRIBE_OK を受信する前の subscription が Pending として見えることを確認する。"""
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)

    entry = client.subscription(request_id)
    assert entry is not None
    assert entry["state"] == "pending"
    # alias は SUBSCRIBE_OK を受信するまで確定しない
    assert entry["track_alias"] is None

    # SUBSCRIBE_OK を受信すると Established になり alias が入る
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    ok = server.send_subscribe_ok(request_id, 7, {}, {})
    client.receive_request_stream(4, _message_data(ok[0]), "local")

    established = client.subscription(request_id)
    assert established is not None
    assert established["state"] == "established"
    assert established["track_alias"] == 7


def test_request_ok_event_reports_the_response_metadata() -> None:
    """
    応答イベントが SUBSCRIBE_OK のパラメータと Track Properties を運ぶことを確認する。

    状態機械のイベントは応答のパラメータしか運ばないため、Track Properties は受信した
    生バイト列から取り出す。パラメータは型番号をキーにしたエンコード済みバイト列の
    辞書であり、Track Properties は偶数型が `int`、奇数型が `bytes` の辞書である
    (draft-ietf-moq-transport-23 §9.19 (Control Message Parameters) /
    §8.4 (Track and Object Properties))。
    """
    # 購読を確立し、SUBSCRIBE_OK にパラメータと Track Properties を載せる
    client, server = _setup()
    subscribe_events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(subscribe_events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(subscribe_events[0]), "peer")
    ok = server.send_subscribe_ok(
        request_id,
        1,
        {moqt.PARAM_LARGEST_OBJECT: (3, 4)},
        {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 200, 0x0D: b"\x01\x02"},
    )

    # 応答は request_ok イベントとして届く
    events = client.receive_request_stream(4, _message_data(ok[0]), "local")
    accepted = [event for event in events if event.kind == "request_ok"]

    assert len(accepted) == 1
    # LARGEST_OBJECT は Group ID と Object ID の 2 つの vi64 である
    # (draft-ietf-moq-transport-23 §9.19.17 (LARGEST OBJECT Parameter))
    assert accepted[0].parameters is not None
    assert accepted[0].parameters[moqt.PARAM_LARGEST_OBJECT] == encode_varint(3) + encode_varint(4)
    assert accepted[0].track_properties == {
        moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 200,
        0x0D: b"\x01\x02",
    }


def test_request_ok_event_without_track_properties_reports_an_empty_dict() -> None:
    """
    Track Properties を運ばない応答ではイベントの値が空の辞書になることを確認する。

    REQUEST_OK が Track Properties を運べるのは TRACK_STATUS への応答だけであり、
    TRACK_STATUS の受信側を状態機械は扱わない。ここでは購読の REQUEST_UPDATE_OK を
    使って、Track Properties を運ばない応答を確かめる
    (draft-ietf-moq-transport-23 §9.3 (REQUEST_OK) / §9.5 (REQUEST_UPDATE))。
    """
    client, server = _setup()
    subscribe_events = client.send_subscribe([b"ns"], b"t", {})
    subscription_request_id = _request_id(subscribe_events[0])
    client.register_local_request_stream(4, subscription_request_id)
    server.receive_request_stream(4, _message_data(subscribe_events[0]), "peer")
    ok = server.send_subscribe_ok(subscription_request_id, 1, {}, {})
    client.receive_request_stream(4, _message_data(ok[0]), "local")

    # REQUEST_UPDATE への応答は同じ request stream で届く
    update_events = client.send_request_update(subscription_request_id, {})
    server.receive_request_stream(4, _message_data(update_events[0]), "peer")
    response = server.send_request_ok(subscription_request_id, {moqt.PARAM_EXPIRES: 1000}, {})

    received = client.receive_request_stream(4, _message_data(response[0]), "local")
    accepted = [event for event in received if event.kind == "request_ok"]

    assert len(accepted) == 1
    # 応答が Track Properties を運ばない場合は空の辞書であり、`None` ではない
    assert accepted[0].track_properties == {}


def test_fetch_state_accessors_report_the_fetch() -> None:
    """fetch の状態を Request ID から照会できることを確認する。"""
    client, server = _setup()
    request_id = _fetch_round_trip(client, server, 4)

    entry = client.fetch(request_id)
    assert entry is not None
    assert entry["request_id"] == request_id
    assert entry["state"] == "established"
    assert entry["my_role"] == "subscriber"
    assert entry["namespace"] == [b"fetch-ns"]
    assert entry["track_name"] == b"fetch-track"
    # FETCH_OK で確定した終端情報が入る
    # (draft-ietf-moq-transport-23 §9.3 (FETCH_OK))
    assert entry["end_location"] == (0, 0)
    assert entry["expires_ms"] is None
    assert entry["response_received"] is True

    assert client.fetches() == {request_id: entry}
    assert client.fetch(request_id + 100) is None

    # publisher 側からは publisher として見える
    publisher_entry = server.fetch(request_id)
    assert publisher_entry is not None
    assert publisher_entry["my_role"] == "publisher"


def test_fetch_state_survives_request_stream_fin_after_fetch_ok() -> None:
    """
    FETCH_OK の後に bidi request stream が FIN で閉じても、fetch の状態が fetch
    データストリームの終端まで Established のまま維持されることを確認する。

    draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management): subscriber は
    FETCH データストリームが FIN / reset を受けるまで FETCH state を保持する。
    relay は FETCH_OK の後に bidi request stream を FIN で閉じ、その後に FETCH
    データストリームを届けることがある。request stream の FIN で fetch を
    Terminated にすると、遅れて届く FETCH_HEADER を拒否してしまう。
    """
    client, server = _setup()
    request_id = _fetch_round_trip(client, server, 4)

    # peer が bidi request stream の送信方向を FIN で閉じる
    server.receive_request_stream_closed(4, False, None)
    events = client.receive_request_stream_closed(4, False, None)
    assert "request_terminated" in [event.kind for event in events]
    entry = client.fetch(request_id)
    assert entry is not None
    assert entry["state"] == "established"

    # bidi request stream の FIN 後に届いた fetch データストリームを受け付ける
    header = moqt.FetchEncoder(request_id).header()
    objects, _events = client.receive_data_stream(2, header, moqt.FETCH_HEADER_TYPE)
    assert objects == []

    # fetch データストリームの終端で fetch が Terminated になる
    client.receive_data_stream_closed(2, False)
    entry = client.fetch(request_id)
    assert entry is not None
    assert entry["state"] == "terminated"


def test_received_fetch_stream_resolves_descending_group_ids() -> None:
    """
    GROUP_ORDER が Descending の fetch ストリームで Group ID が降順に解決されることを確認する。

    Group ID は直前のオブジェクトからの差分であり、解決方向は FETCH の GROUP_ORDER で
    決まる (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter) /
    §11.4.1.1 (Flags))。Ascending 前提で解決すると Group ID が誤った値になる。
    """
    client, server = _setup()
    # GROUP_ORDER = 0x02 (Descending) で FETCH を送る
    request_id = _fetch_round_trip(client, server, 4, {moqt.PARAM_GROUP_ORDER: 0x02})
    entry = client.fetch(request_id)
    assert entry is not None
    assert entry["group_order"] == 0x02

    # 1 件目は Group 8 / Object 1 を絶対値で書く。Flags は Subgroup ID 明示 (0x03)、
    # Group ID Delta あり (0x08)、Object ID Delta あり (0x04)、Publisher Priority (0x10)
    first = (
        encode_varint(0x1F)
        + encode_varint(8)
        + encode_varint(0)
        + encode_varint(1)
        + bytes([128])
        + encode_varint(len(b"group-8"))
        + b"group-8"
    )
    # 2 件目は Group 7 を Descending の差分 0 (8 - 7 - 1) で書く。Group が変わるため
    # Object ID は絶対値になる
    second = (
        encode_varint(0x1F)
        + encode_varint(0)
        + encode_varint(0)
        + encode_varint(0)
        + bytes([128])
        + encode_varint(len(b"group-7"))
        + b"group-7"
    )
    stream = encode_varint(moqt.FETCH_HEADER_TYPE) + encode_varint(request_id) + first + second

    _objects, events = client.receive_data_stream(2, stream, moqt.FETCH_HEADER_TYPE)

    objects = [event for event in events if event.kind == "object"]
    assert [(event.group_id, event.object_id) for event in objects] == [(8, 1), (7, 0)]
    assert [event.data for event in objects] == [b"group-8", b"group-7"]


def test_received_fetch_stream_waits_for_the_fetch_header() -> None:
    """
    FETCH_HEADER が複数の断片に分かれても Group Order が反映されることを確認する。

    fetch ストリームのデコーダは、Request ID を運ぶ FETCH_HEADER をデコードできるまで
    作らない。Group Order は Request ID から引くため、ヘッダが途中で切れた断片では
    デコードを保留し、続きの到着後に解決する
    (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter))。
    """
    client, server = _setup()
    request_id = _fetch_round_trip(client, server, 4, {moqt.PARAM_GROUP_ORDER: 0x02})

    # 1 件目は Group 5 を絶対値で、2 件目は Group 4 を Descending の差分 0 で書く
    first = (
        encode_varint(0x1F)
        + encode_varint(5)
        + encode_varint(0)
        + encode_varint(2)
        + bytes([128])
        + encode_varint(len(b"first"))
        + b"first"
    )
    second = (
        encode_varint(0x1F)
        + encode_varint(0)
        + encode_varint(0)
        + encode_varint(0)
        + bytes([128])
        + encode_varint(len(b"second"))
        + b"second"
    )

    # stream type だけの断片ではヘッダが揃わないため、何もデコードしない
    _objects, events = client.receive_data_stream(
        2, encode_varint(moqt.FETCH_HEADER_TYPE), moqt.FETCH_HEADER_TYPE
    )
    assert events == []

    # 続きの断片でヘッダとオブジェクトが揃う
    rest = encode_varint(request_id) + first + second
    _objects, events = client.receive_data_stream(2, rest, None)

    objects = [event for event in events if event.kind == "object"]
    assert [(event.group_id, event.object_id) for event in objects] == [(5, 2), (4, 0)]
    assert [event.data for event in objects] == [b"first", b"second"]


def test_track_status_state_accessors_report_the_response() -> None:
    """TRACK_STATUS の状態を Request ID から照会できることを確認する。

    TRACK_STATUS は publisher が応答する request である
    (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。応答が届かないまま
    request stream が終端すると、状態機械は応答をエラーとして記録する。
    """
    client, _server = _setup()
    events = client.send_track_status([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)

    entry = client.track_status_request(request_id)
    assert entry is not None
    assert entry["request_id"] == request_id
    assert entry["namespace"] == [b"ns"]
    assert entry["track_name"] == b"t"
    # 応答が届くまでは pending である
    assert entry["response"] == "pending"
    assert entry["largest_location"] is None

    assert client.track_status_requests() == {request_id: entry}
    assert client.track_status_request(request_id + 100) is None

    # 応答前に request stream が終端するとエラーとして記録される
    client.receive_request_stream_closed(4, False, None)
    closed = client.track_status_request(request_id)
    assert closed is not None
    assert closed["response"] == "error"
    assert closed["largest_location"] is None


def test_track_status_state_accessor_reports_an_ok_response() -> None:
    """TRACK_STATUS の応答が届いた場合に ok と LARGEST_OBJECT が読めることを確認する。

    draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS): "If successful, the publisher
    responds with a TRACK_STATUS_OK with the same parameters and Track Properties it would
    have set in a SUBSCRIBE_OK." TRACK_STATUS_OK が運べるパラメータは LARGEST_OBJECT だけ
    である (§9.19.1 (Parameter Scope))。
    """
    client, server = _setup()
    status_events = client.send_track_status([b"ns"], b"t", {})
    status_request_id = _request_id(status_events[0])
    client.register_local_request_stream(4, status_request_id)
    server.receive_request_stream(4, _message_data(status_events[0]), "peer")

    # TRACK_STATUS_OK は LARGEST_OBJECT を運べる
    # (draft-ietf-moq-transport-23 §9.19.17 (LARGEST OBJECT Parameter))
    ok = server.send_request_ok(
        status_request_id,
        {moqt.PARAM_LARGEST_OBJECT: (3, 4)},
        {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 200},
    )
    received = client.receive_request_stream(4, _message_data(ok[0]), "local")

    # TRACK_STATUS_OK が運んだ Track Properties は request_ok イベントに載る
    accepted = [event for event in received if event.kind == "request_ok"]
    assert len(accepted) == 1
    assert accepted[0].track_properties == {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 200}

    entry = client.track_status_request(status_request_id)
    assert entry is not None
    assert entry["response"] == "ok"
    assert entry["largest_location"] == (3, 4)


def test_terminated_subscription_is_forgotten_only_after_cleanup_is_ready() -> None:
    """
    終了した subscription を cleanup 可能になってから回収することを確認する。

    購読が終了しても同じ Request ID への参照が残っている可能性があるため、回収は
    `subscription_cleanup_ready` が真を返したときだけ行う。終了前に `forget_subscription`
    を呼んでも状態機械は変化しない
    (draft-ietf-moq-transport-23 §3.1.2 (Subscription State Management))。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    # 確立中の subscription は回収できない
    assert client.subscription_cleanup_ready(request_id) is False
    assert client.forget_subscription(request_id) is False
    assert client.subscription(request_id) is not None
    # 保持していない Request ID は照会も回収もできない
    assert client.subscription_cleanup_ready(9999) is None
    assert client.forget_subscription(9999) is False

    # 購読を終了すると回収できるようになる
    client.stop_sending(request_id)
    assert client.subscription_cleanup_ready(request_id) is True
    assert client.forget_subscription(request_id) is True
    assert client.subscription(request_id) is None
    # 回収後の照会と二重の回収は安全である
    assert client.subscription_cleanup_ready(request_id) is None
    assert client.forget_subscription(request_id) is False


def test_subscription_cannot_be_forgotten_while_publish_done_is_pending() -> None:
    """
    保留中の PUBLISH_DONE がある購読は、終端状態でも回収できないことを確認する。

    draft-ietf-moq-transport-23 §9.5.1 (Updating Subscriptions) は、更新を拒否した
    publisher に PUBLISH_DONE の送信を求める。§9.9 (PUBLISH_DONE) により、その
    送信はデータストリームが閉じるまで待つ。moqt-rs の d958613 は、保留中の間は
    回収可能と判定しないようにした。節番号と規則は将来の draft 改版で変わりうる。
    """
    client, server = _setup()
    request_stream_id = 4
    data_stream_id = 3
    request_id = _subscribe_round_trip(client, server, request_stream_id)
    server.send_subgroup_header(data_stream_id, request_id, 1, 0)

    # データストリームが開いた状態で REQUEST_UPDATE を拒否すると、先に REQUEST_ERROR だけを送る。
    update = client.send_request_update(request_id, {})
    server.receive_request_stream(request_stream_id, _message_data(update[0]), "peer")
    rejected = server.send_request_error(
        request_id, moqt.REQUEST_INTERNAL_ERROR, 0, "update failed"
    )
    assert [event.kind for event in rejected] == ["send_on_stream"]
    message, _ = decode_message(_message_data(rejected[0]))
    assert message.kind == "request_error"
    assert rejected[0].fin is False

    subscription = server.subscription(request_id)
    assert subscription is not None
    assert subscription["state"] == "terminated"
    assert server.subscription_cleanup_ready(request_id) is False
    assert server.forget_subscription(request_id) is False

    # データストリームの終端で保留中の PUBLISH_DONE が送られ、その後に回収できる。
    done = server.send_data_stream_closed(data_stream_id)
    assert [event.kind for event in done] == ["send_on_stream"]
    message, _ = decode_message(_message_data(done[0]))
    assert message.kind == "publish_done"
    assert message.body["status_code"] == moqt.PUBLISH_DONE_UPDATE_FAILED
    assert done[0].fin is True
    assert server.subscription_cleanup_ready(request_id) is True
    assert server.forget_subscription(request_id) is True


def test_terminated_fetch_is_forgotten_only_after_cleanup_is_ready() -> None:
    """
    終了した fetch を cleanup 可能になってから回収することを確認する。

    fetch は subscriber 側の cancel で `Terminated` になり、受信中のデータストリームが
    無くなった時点で回収できる。終了前に `forget_fetch` を呼んでも状態機械は変化しない
    (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
    """
    client, server = _setup()
    request_id = _fetch_round_trip(client, server, 4)

    # 確立中の fetch は回収できない
    assert client.fetch_cleanup_ready(request_id) is False
    assert client.forget_fetch(request_id) is False
    assert client.fetch(request_id) is not None
    assert client.fetch_cleanup_ready(9999) is None
    assert client.forget_fetch(9999) is False

    # cancel すると回収できるようになる
    client.send_fetch_stop_sending(request_id)
    assert client.fetch_cleanup_ready(request_id) is True
    assert client.forget_fetch(request_id) is True
    assert client.fetch(request_id) is None
    # 回収後の照会と二重の回収は安全である
    assert client.fetch_cleanup_ready(request_id) is None
    assert client.forget_fetch(request_id) is False


def test_track_status_is_forgotten_only_after_the_response() -> None:
    """
    応答済みの TRACK_STATUS だけを回収できることを確認する。

    状態機械は TRACK_STATUS の受信側を扱わないため、relay が返す REQUEST_OK を
    購読の REQUEST_UPDATE_OK として生成し、TRACK_STATUS の request stream へ流し込む。
    応答が載る bidi request stream の終端を通知した後は request stream の対応が消えるため
    回収できない (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。
    """
    client, server = _setup()
    status_events = client.send_track_status([b"ns"], b"t", {})
    status_request_id = _request_id(status_events[0])
    client.register_local_request_stream(4, status_request_id)

    # 応答前の TRACK_STATUS は回収できない
    assert client.forget_track_status(status_request_id) is False
    assert client.track_status_request(status_request_id) is not None
    # 保持していない Request ID も回収できない
    assert client.forget_track_status(9999) is False

    # 購読の REQUEST_UPDATE_OK と同じ REQUEST_OK を応答として流し込む
    subscribe_events = client.send_subscribe([b"ns"], b"t", {})
    subscription_request_id = _request_id(subscribe_events[0])
    client.register_local_request_stream(8, subscription_request_id)
    server.receive_request_stream(8, _message_data(subscribe_events[0]), "peer")
    accepted = server.send_subscribe_ok(subscription_request_id, 1, {}, {})
    client.receive_request_stream(8, _message_data(accepted[0]), "local")
    update_events = client.send_request_update(subscription_request_id, {})
    server.receive_request_stream(8, _message_data(update_events[0]), "peer")
    ok = server.send_request_ok(subscription_request_id, {}, {})
    client.receive_request_stream(4, _message_data(ok[0]), "local")

    # 応答後は回収できる
    assert client.forget_track_status(status_request_id) is True
    assert client.track_status_request(status_request_id) is None
    # 回収後の二重の回収は安全である
    assert client.forget_track_status(status_request_id) is False


def test_track_status_is_forgotten_after_the_stream_ended_without_a_response() -> None:
    """
    応答前に request stream が終端した TRACK_STATUS を回収できることを確認する。

    応答が届かないまま終端した場合は REQUEST_ERROR として記録されるため、状態機械は
    回収できる。回収後は Request ID の照会も二重の回収も安全である
    (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。
    """
    client, _server = _setup()
    events = client.send_track_status([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)

    # 終端通知の後はエラー応答として記録され、回収できる
    client.receive_request_stream_closed(4, False, None)
    assert client.forget_track_status(request_id) is True
    assert client.track_status_request(request_id) is None
    assert client.forget_track_status(request_id) is False


def test_goaway_drain_accessors_report_blocking_requests() -> None:
    """GOAWAY の drain を妨げている request を照会できることを確認する。

    購読が cleanup 可能になるまで drain は完了せず、妨げている Request ID が
    snapshot に入る (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration))。
    """
    client, server = _setup()
    subscription_request_id = _subscribe_round_trip(client, server, 4)
    fetch_request_id = _fetch_round_trip(client, server, 8)
    status_events = client.send_track_status([b"ns"], b"t", {})
    status_request_id = _request_id(status_events[0])
    client.register_local_request_stream(12, status_request_id)

    assert client.goaway_drain_ready() is False
    snapshot = client.goaway_drain_snapshot()
    assert snapshot["blocking_subscription_request_ids"] == [subscription_request_id]
    assert snapshot["blocking_fetch_request_ids"] == [fetch_request_id]
    assert snapshot["blocking_track_status_request_ids"] == [status_request_id]

    # 応答前に request stream が終端した TRACK_STATUS は drain を妨げない
    client.receive_request_stream_closed(12, False, None)
    assert client.goaway_drain_snapshot()["blocking_track_status_request_ids"] == []

    # 購読を終了して破棄すると、その購読は drain を妨げなくなる
    client.stop_sending(subscription_request_id)
    assert client.forget_subscription(subscription_request_id) is True
    assert client.goaway_drain_snapshot()["blocking_subscription_request_ids"] == []

    assert client.goaway_drain_ready() is False
    # fetch を cancel して破棄すると drain が完了する
    client.send_fetch_stop_sending(fetch_request_id)
    assert client.forget_fetch(fetch_request_id) is True
    assert client.goaway_drain_ready() is True
    assert client.goaway_drain_snapshot() == {
        "blocking_subscription_request_ids": [],
        "blocking_fetch_request_ids": [],
        "blocking_track_status_request_ids": [],
    }


def test_goaway_drain_ready_event_is_emitted_once() -> None:
    """自側 GOAWAY の drain 完了が 1 回だけイベントで通知されることを確認する。

    draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration): GOAWAY を送った側は
    open request が無くなった時点で NO_ERROR でセッションを閉じるのが RECOMMENDED である。
    状態機械は `goaway_drain_ready` を毎 tick ポーリングしなくて済むよう、drain 完了を
    1 回だけイベントで通知する。
    """
    client, _server = _setup()
    # 開いている request が無いため、GOAWAY の送信直後から drain は完了している
    client.send_goaway(b"", 5000)

    assert [event.kind for event in client.tick(1000)] == ["goaway_drain_ready"]
    # 同じセッションでは 2 回目以降の tick で発行しない
    assert client.tick(1100) == []


def test_open_outgoing_fill_stream_count_reports_open_streams() -> None:
    """open 中の送信 fill fetch stream 数を照会できることを確認する。

    fill fetch stream は publisher が開き、1 つの subscription に複数本が同時に
    開くことがある。stream を終端すると索引から外れる
    (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)
    # fill fetch stream を開いていない状態では 0 本である
    assert server.open_outgoing_fill_stream_count(request_id) == 0
    assert server.open_outgoing_fill_stream_count(request_id + 100) == 0
    # subscriber 側は fill fetch stream を開かない
    assert client.open_outgoing_fill_stream_count(request_id) == 0

    # publisher が fill fetch stream を開くと本数が増える
    server.send_fill_fetch_header(12, request_id)
    assert server.open_outgoing_fill_stream_count(request_id) == 1

    # 終端した stream は open 中の本数に数えない
    server.send_fetch_data_stream_closed(12)
    assert server.open_outgoing_fill_stream_count(request_id) == 0


def test_session_state_accessors_do_not_change_the_session() -> None:
    """照会を繰り返してもセッションの状態が変化しないことを確認する。

    getter は状態機械の読み出しだけを行い、イベントを生成しない。照会の後も
    新しい request を往復できることで、状態機械が壊れていないことを確かめる。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    def snapshot() -> tuple[object, ...]:
        """照会系 API が返す値をすべて集める。"""
        return (
            client.state(),
            client.established,
            client.last_error,
            client.peer_max_auth_token_cache_size,
            client.peer_alias_retention_ms,
            client.control_message_timeout_ms,
            client.data_stream_timeout_ms,
            client.goaway_drain_ready(),
            client.goaway_drain_snapshot(),
            client.subscriptions(),
            client.fetches(),
            client.track_status_requests(),
            client.open_outgoing_fill_stream_count(request_id),
            client.subscription(request_id),
        )

    # 2 回目以降の照会でも同じ内容が返る
    assert snapshot() == snapshot()

    # 照会の後も状態機械は request を往復できる
    second_request_id = _subscribe_round_trip(client, server, 8, track_alias=2)
    assert second_request_id != request_id
    assert set(client.subscriptions()) == {request_id, second_request_id}
    assert client.state() == "established"


# ─── セッションの既定値 ─────────────────────────────────────


def test_session_defaults_are_exported() -> None:
    """セッションの既定値が `moqt.moqt` から参照できることを確認する。

    (draft-ietf-moq-transport-23 §10.5 (DEFAULT PUBLISHER GROUP ORDER) /
     §3.1.3 (Track Alias) / §9.2 (GOAWAY) / §9.9 (PUBLISH_DONE))
    """
    assert moqt.DEFAULT_PUBLISHER_GROUP_ORDER_ASCENDING == 0x1
    assert moqt.MAX_NEW_SESSION_URI_LENGTH == 8192
    # MOQT URI の上限は GOAWAY の New Session URI の上限と同じ値である
    assert moqt.MAX_MOQT_URL_LENGTH == 8192
    assert moqt.DEFAULT_PEER_ALIAS_RETENTION_MS > 0
    assert moqt.PUBLISH_DONE_STREAM_COUNT_UNKNOWN == 0xFFFF_FFFF_FFFF_FFFF


def test_goaway_accepts_a_new_session_uri_at_the_length_limit() -> None:
    """`MAX_NEW_SESSION_URI_LENGTH` ちょうどの URI を GOAWAY が受け付けることを確認する。

    (draft-ietf-moq-transport-23 §9.2 (GOAWAY))
    """
    client, server = _setup()
    uri = b"a" * moqt.MAX_NEW_SESSION_URI_LENGTH

    events = server.send_goaway(uri, 5000)

    assert [event.kind for event in events] == ["send_control"]
    kinds = [event.kind for event in client.receive_control(_event_data(events[0]))]
    assert "goaway" in kinds


def test_goaway_rejects_a_new_session_uri_beyond_the_length_limit() -> None:
    """`MAX_NEW_SESSION_URI_LENGTH` を超える URI を GOAWAY が拒否することを確認する。

    (draft-ietf-moq-transport-23 §9.2 (GOAWAY))
    """
    _client, server = _setup()
    uri = b"a" * (moqt.MAX_NEW_SESSION_URI_LENGTH + 1)

    with pytest.raises(RuntimeError, match="new_session_uri exceeds"):
        server.send_goaway(uri, 5000)


# ─── Subgroup ID のエンコードモード ─────────────────────────


def _received_subgroup_stream(
    first_object_id: int,
    payload: bytes,
    *,
    subgroup_id_mode: int,
    subgroup_id: int | None = None,
    group_id: int = 7,
) -> bytes:
    """受信側へ流し込む subgroup ストリームのバイト列を組み立てる。

    Type Flags は PROPERTIES bit (0x01)、SUBGROUP_ID_MODE (bits 1-2、mask 0x06)、
    END_OF_GROUP bit (0x08)、bit 4 (0x10、必須)、DEFAULT_PRIORITY bit (0x20)、
    FIRST_OBJECT bit (0x40) から成る
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    # bit 4 は常に 1 であり、Publisher Priority を省略するため DEFAULT_PRIORITY bit を立てる
    type_byte = 0x10 | 0x20 | subgroup_id_mode
    data = bytearray()
    data += encode_varint(type_byte)
    data += encode_varint(1)
    data += encode_varint(group_id)
    if subgroup_id is not None:
        data += encode_varint(subgroup_id)
    # 最初の Object の Object ID Delta は Object ID そのものである
    data += encode_varint(first_object_id)
    data += encode_varint(len(payload))
    data += payload
    return bytes(data)


def test_received_subgroup_resolves_the_subgroup_id_from_the_first_object() -> None:
    """
    Subgroup ID を最初の Object ID として決めるモードの受信を確認する。

    ヘッダに Subgroup ID フィールドが無いため、ヘッダ受信直後は Subgroup ID が決まらず、
    最初の Object を受信した時点で確定する
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    # SUBGROUP_ID_MODE = 0b01 (最初の Object ID が Subgroup ID)
    stream = _received_subgroup_stream(9, b"resolved", subgroup_id_mode=0x02)

    # ヘッダと Object を 1 度に渡すと、最初の Object の ID が Subgroup ID として載る
    objects, events = client.receive_data_stream(2, stream, 0x10)
    assert len(objects) == 1
    accepted = [event for event in events if event.kind == "object"]
    assert len(accepted) == 1
    assert accepted[0].object_id == 9
    assert accepted[0].subgroup_id == 9
    assert accepted[0].data == b"resolved"


def test_received_subgroup_header_alone_does_not_resolve_the_subgroup_id() -> None:
    """
    Object を受信する前は Subgroup ID が決まらないことを確認する。

    SUBGROUP_ID_MODE が 0b01 のヘッダには Subgroup ID フィールドが無いため、最初の
    Object を受信するまで Subgroup ID は確定しない
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    # ヘッダだけを渡すと Object は 1 件も届かない
    header = encode_varint(0x32) + encode_varint(1) + encode_varint(7)
    objects, events = client.receive_data_stream(2, header, 0x10)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []

    # ヘッダに続けて Object を渡すと Subgroup ID が確定する
    payload = b"after-header"
    object_data = encode_varint(9) + encode_varint(len(payload)) + payload
    objects, events = client.receive_data_stream(2, object_data, None)
    assert len(objects) == 1
    accepted = [event for event in events if event.kind == "object"]
    assert len(accepted) == 1
    assert accepted[0].object_id == 9
    assert accepted[0].subgroup_id == 9


def test_received_subgroup_keeps_the_first_object_id_as_the_subgroup_id() -> None:
    """
    Subgroup ID を最初の Object ID として決めるモードで、2 個目以降の Object にも
    同じ Subgroup ID が載ることを確認する。

    Subgroup ID は最初の Object ID であり、後続 Object の ID に追随しない
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    header = encode_varint(0x32) + encode_varint(1) + encode_varint(7)
    first = encode_varint(9) + encode_varint(5) + b"first"
    # 2 個目以降の Object ID は prev + delta + 1 で解決される
    # (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    second = encode_varint(0) + encode_varint(6) + b"second"

    objects, events = client.receive_data_stream(2, header + first + second, 0x10)
    assert len(objects) == 2
    accepted = [event for event in events if event.kind == "object"]
    assert [(event.object_id, event.subgroup_id) for event in accepted] == [
        (9, 9),
        (10, 9),
    ]


def test_received_subgroup_reports_an_explicit_subgroup_id_from_the_header() -> None:
    """
    Subgroup ID を明示するモードではヘッダの値がそのまま載ることを確認する。

    SUBGROUP_ID_MODE が 0b10 のヘッダは Subgroup ID フィールドを持ち、Object の受信を
    待たずに確定する (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    # SUBGROUP_ID_MODE = 0b10 (Subgroup ID フィールドが存在する)
    stream = _received_subgroup_stream(0, b"explicit", subgroup_id_mode=0x04, subgroup_id=3)
    objects, events = client.receive_data_stream(2, stream, 0x10)

    assert len(objects) == 1
    accepted = [event for event in events if event.kind == "object"]
    assert len(accepted) == 1
    assert accepted[0].subgroup_id == 3


def test_received_subgroup_before_subscribe_ok_is_delivered_after_acceptance() -> None:
    """
    購読が確定する前に届いた subgroup が購読の確定後に配信されることを確認する。

    SUBSCRIBE_OK は bidi ストリーム、subgroup は uni ストリームで届くため、
    subscriber が SUBSCRIBE_OK を処理するより先にオブジェクトを処理することがある。
    この並び順でもセッションを落とさず、購読の確定後にオブジェクトを配信する
    (draft-ietf-moq-transport-23 §3.1.3 (Track Alias))。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    subscribe_ok = server.send_subscribe_ok(request_id, 1, {}, {})

    # SUBSCRIBE_OK を渡す前にヘッダと Object を 1 度に投入する
    stream = _received_subgroup_stream(0, b"early", subgroup_id_mode=0x00)
    objects, events = client.receive_data_stream(2, stream, 0x10)

    # 購読が確定していないため状態機械へは渡さず、保留する
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []
    assert client.state() == "established"

    # SUBSCRIBE_OK を処理してから再試行すると配信される
    client.receive_request_stream(4, _message_data(subscribe_ok[0]), "local")
    retried = client.retry_pending_data_streams()

    accepted = [event for event in retried if event.kind == "object"]
    assert len(accepted) == 1
    assert accepted[0].object_id == 0
    assert accepted[0].data == b"early"
    assert accepted[0].group_id == 7
    assert accepted[0].acceptance == "accepted"


def test_received_subgroup_before_subscribe_ok_survives_fragmentation() -> None:
    """
    購読が確定する前の subgroup が断片に分かれていても配信されることを確認する。

    ヘッダと Object が別の断片で届くと、ヘッダを受理できないまま Object の断片だけが
    届く。この場合もセッションを落とさず、購読の確定後にオブジェクトを配信する。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    subscribe_ok = server.send_subscribe_ok(request_id, 1, {}, {})

    # ヘッダと Object を別々の断片で投入する
    header = encode_varint(0x30) + encode_varint(1) + encode_varint(7)
    payload = b"split"
    object_data = encode_varint(0) + encode_varint(len(payload)) + payload

    objects, events = client.receive_data_stream(2, header, 0x10)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []

    objects, events = client.receive_data_stream(2, object_data, None)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []
    assert client.state() == "established"

    # 購読の確定後に再試行すると、分割されていてもオブジェクトが配信される
    client.receive_request_stream(4, _message_data(subscribe_ok[0]), "local")
    retried = client.retry_pending_data_streams()

    accepted = [event for event in retried if event.kind == "object"]
    assert len(accepted) == 1
    assert accepted[0].data == payload


def test_received_subgroup_for_an_unknown_alias_does_not_close_the_session() -> None:
    """
    購読に紐づかない subgroup が保留の上限を超えたら捨てられることを確認する。

    購読が成立しないまま未知の Track Alias のストリームが届き続けても、
    受信経路が例外を送出せずセッションが継続することを確認する。
    """
    client, server = _setup()
    # server は track alias 2 で購読を確立する
    _subscribe_round_trip(client, server, 4, track_alias=2)

    # 購読していない track alias 1 のストリームを上限まで肥大させる
    oversized = b"\x00" * (128 * 1024 + 1)
    client.receive_data_stream(7, oversized, 0x10)

    # 以後の断片は読み捨てられ、セッションも例外も発生しない
    objects, events = client.receive_data_stream(7, b"\x00", 0x10)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []
    assert client.state() == "established"


def test_received_subgroup_filtered_out_is_ignored_without_closing_the_session() -> None:
    """
    フィルタで落ちた subgroup を例外なしに読み捨てることを確認する。

    購読が確定していても、Location Filter を通らない Group のストリームは
    `FilteredOut` になる。再試行しても結果は変わらないため、このストリームは
    以後読み捨て、セッションを落とさない
    (draft-ietf-moq-transport-23 §3.1 (Subscriptions) のフィルタ再適用)。
    """
    client, server = _setup()
    # Group 9 以降だけを購読する Location Filter。
    # パラメータの値は型付きの LocationFilter をそのまま渡せる
    absolute = LocationFilter("absolute_start", start_group=9, start_object=0)
    events = client.send_subscribe([b"ns"], b"t", {moqt.PARAM_LOCATION_FILTER: absolute})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    # フィルタの判定は状態機械が行うため、応答の内容は使わない
    server.send_subscribe_ok(request_id, 1, {}, {})

    # フィルタを通らない Group 7 のストリームを投入する
    stream = _received_subgroup_stream(0, b"filtered", subgroup_id_mode=0x00, group_id=7)
    objects, events = client.receive_data_stream(5, stream, 0x10)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []
    assert client.state() == "established"

    # 同じストリームへ続きを投入しても例外にならない
    objects, events = client.receive_data_stream(5, b"", 0x10)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []
    assert client.state() == "established"


def test_received_datagram_before_subscribe_ok_is_delivered_after_acceptance() -> None:
    """
    購読が確定する前に届いたデータグラムが購読の確定後に受理されることを確認する。

    データグラムにも SUBSCRIBE_OK の処理順の逆転がありうる。購読が確定していない
    間は `unknown_track_alias` を返して破棄し、購読の確定後に届いた同じデータグラムは
    オブジェクトとして受理する (draft-ietf-moq-transport-23 §11.2 (Datagrams))。
    """
    client, server = _setup()
    events = client.send_subscribe([b"ns"], b"t", {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    subscribe_ok = server.send_subscribe_ok(request_id, 1, {}, {})

    datagram = _object_datagram(1, 7, 0, b"early", None)

    # 購読が確定していない間は受理されず、破棄される
    events = client.receive_datagram(datagram)
    assert [event.kind for event in events] == ["unknown_track_alias"]

    # 購読の確定後は同じデータグラムがオブジェクトとして受理される
    client.receive_request_stream(4, _message_data(subscribe_ok[0]), "local")
    events = client.receive_datagram(datagram)

    accepted = [event for event in events if event.kind == "object"]
    assert len(accepted) == 1
    assert accepted[0].data == b"early"


def test_send_subgroup_header_uses_the_first_object_id_mode() -> None:
    """
     Subgroup ID を最初の Object ID として決めるモードで送信できることを確認する。

     このモードでは Subgroup ID フィールドを送らないため、ヘッダは Type Flags、
     Track Alias、Group ID だけになる。状態機械は最初の Object の送信で Subgroup ID を
    確定する (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    # client が PUBLISH で配信し、server が購読する経路で publisher 側の状態を作る
    client, server = _setup()
    events = client.send_publish([b"ns"], b"t", 1, {}, {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    reply = server.send_request_ok(request_id, {}, {})
    client.receive_request_stream(4, _message_data(reply[0]), "local")

    # SUBGROUP_ID_MODE = 0b01 でヘッダを登録する
    sent = client.send_subgroup_header(
        8,
        request_id,
        1,
        7,
        None,
        moqt.SUBGROUP_ID_MODE_FIRST_OBJECT_ID,
        None,
        False,
        False,
        False,
    )
    assert [event.kind for event in sent] == []

    # 最初の Object を送ると Subgroup ID が確定する
    reply_events = client.send_subgroup_object(8, 9, None)
    assert [event.kind for event in reply_events[1]] == []


def test_send_subgroup_header_rejects_a_subgroup_id_in_the_first_object_id_mode() -> None:
    """
    Subgroup ID を渡しながら最初の Object ID モードを選べないことを確認する。

    このモードのヘッダに Subgroup ID フィールドは無いため、値の指定は wire と状態機械の
    食い違いになる (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    client, server = _setup()
    events = client.send_publish([b"ns"], b"t", 1, {}, {})
    request_id = _request_id(events[0])
    client.register_local_request_stream(4, request_id)
    server.receive_request_stream(4, _message_data(events[0]), "peer")
    reply = server.send_request_ok(request_id, {}, {})
    client.receive_request_stream(4, _message_data(reply[0]), "local")

    with pytest.raises(ValueError, match="subgroup_id must be omitted"):
        client.send_subgroup_header(
            8,
            request_id,
            1,
            7,
            3,
            moqt.SUBGROUP_ID_MODE_FIRST_OBJECT_ID,
            None,
            False,
            False,
            False,
        )

    # Subgroup ID を省略しながら明示モードを選ぶこともできない
    with pytest.raises(ValueError, match="subgroup_id is required"):
        client.send_subgroup_header(
            8,
            request_id,
            1,
            7,
            None,
            moqt.SUBGROUP_ID_MODE_EXPLICIT,
            None,
            False,
            False,
            False,
        )

    # 未知のモードは受け付けない
    with pytest.raises(ValueError, match="unknown subgroup_id_mode"):
        client.send_subgroup_header(
            8,
            request_id,
            1,
            7,
            None,
            "reserved",
            None,
            False,
            False,
            False,
        )


def test_send_object_datagram_evaluates_the_object_status() -> None:
    """
    状態機械が送信するデータグラムの Object Status を評価することを確認する。

    状態機械は送信するオブジェクトの status を見て、Properties を持てるのは Normal
    status だけとする (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
    Python 側は実際に送る status を渡さなければこの検査を受けられない。
    """
    # server が購読を受け、publisher としてデータグラムを送る経路を作る
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    properties = ObjectProperties()
    properties.add(PROP_PRIOR_GROUP_ID_GAP, 2)
    blob = properties.encode()

    # 非 Normal status に Properties を付けると状態機械が拒否する
    with pytest.raises(RuntimeError, match="properties on non-Normal status object"):
        server.send_object_datagram(request_id, 1, 0, blob, moqt.OBJECT_STATUS_END_OF_GROUP)

    # status を渡さなければ同じ Properties を付けたデータグラムを送れる
    allowed, events = server.send_object_datagram(request_id, 1, 0, blob, None)
    assert allowed is True
    assert [event.kind for event in events] == []


def test_send_object_datagram_declares_end_of_group() -> None:
    """
    状態機械へ END_OF_GROUP を渡せることを確認する。

    END_OF_GROUP bit は「同じ Group ID で、この Object ID より大きい Object ID の
    Object は存在しない」ことを宣言する (draft-ietf-moq-transport-23 §11.2.1
    (Object Datagram))。STATUS との同時指定は無効な Type 値であり、状態機械が
    プロトコル違反として拒否する。
    """
    client, server = _setup()
    request_id = _subscribe_round_trip(client, server, 4)

    # END_OF_GROUP を宣言したデータグラムは送信できる
    allowed, events = server.send_object_datagram(request_id, 1, 0, None, None, True)
    assert allowed is True
    assert [event.kind for event in events] == []

    # STATUS と END_OF_GROUP の同時指定は拒否される
    with pytest.raises(RuntimeError, match="STATUS and END_OF_GROUP cannot both be set"):
        server.send_object_datagram(request_id, 1, 1, None, moqt.OBJECT_STATUS_END_OF_GROUP, True)


def test_received_end_of_group_datagram_ends_the_group() -> None:
    """
    END_OF_GROUP を宣言した Group の後続 Object が Malformed Track になることを確認する。

    受信側は宣言位置を Group の終端として記録し、それより大きい Object ID の Object を
    Malformed Track として拒否する
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram) / §12.1 (Malformed Tracks))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    # Group 1 の Object ID 0 が Group の最後であることを宣言する
    events = client.receive_datagram(_object_datagram(1, 1, 0, b"last", None, end_of_group=True))
    objects = [event for event in events if event.kind == "object"]
    assert len(objects) == 1
    assert (objects[0].group_id, objects[0].object_id) == (1, 0)

    # 宣言位置より大きい Object ID は Malformed Track として拒否される
    with pytest.raises(RuntimeError, match="object received after End of Group"):
        client.receive_datagram(_object_datagram(1, 1, 1, b"after the end", None))


def test_mid_object_fin_closes_the_session() -> None:
    """
    オブジェクトのシリアライズ途中で FIN されたストリームを拒否することを確認する。

    draft-ietf-moq-transport-23 §11.3 (Subgroup Streams): "If a stream ends gracefully
    (i.e., the stream terminates with a FIN) in the middle of a serialized Object, the
    session SHOULD be closed with a PROTOCOL_VIOLATION." 受信側は decoder の
    `finish()` で検出し、状態機械へ報告する。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    # Subgroup ヘッダ (SUBGROUP_ID_MODE = 0b01、DEFAULT_PRIORITY) と、ペイロード長 10 を
    # 宣言したオブジェクトヘッダまでを送る
    header = encode_varint(0x32) + encode_varint(1) + encode_varint(7)
    object_header = encode_varint(5) + encode_varint(10)
    objects, events = client.receive_data_stream(2, header + object_header + b"part", 0x10)
    assert objects == []
    assert [event for event in events if event.kind == "object"] == []

    # ペイロードが揃う前に FIN するとセッションが閉じる
    events = client.receive_data_stream_closed(2, False)

    closes = [event for event in events if event.kind == "close"]
    assert len(closes) == 1
    assert closes[0].code == moqt.SESSION_TRUNCATED_OBJECT
    assert "middle of a serialized object" in (closes[0].reason or "")
    assert client.established is False


def test_fetch_mid_object_fin_closes_the_session() -> None:
    """
    fetch ストリームでもオブジェクトの途中で FIN された場合にセッションを閉じることを確認する。

    fetch ストリームのオブジェクトも同じくシリアライズ途中の FIN を拒否する
    (draft-ietf-moq-transport-23 §11.3 (Subgroup Streams))。
    """
    client, server = _setup()
    request_id = _fetch_round_trip(client, server, 4)

    # FETCH_HEADER と、ペイロード長 8 を宣言したオブジェクトヘッダまでを送る
    stream = (
        encode_varint(moqt.FETCH_HEADER_TYPE)
        + encode_varint(request_id)
        + encode_varint(0x1F)
        + encode_varint(5)
        + encode_varint(0)
        + encode_varint(2)
        + bytes([128])
        + encode_varint(8)
        + b"part"
    )
    objects, _events = client.receive_data_stream(2, stream, moqt.FETCH_HEADER_TYPE)
    assert objects == []

    events = client.receive_data_stream_closed(2, False)

    closes = [event for event in events if event.kind == "close"]
    assert len(closes) == 1
    assert closes[0].code == moqt.SESSION_TRUNCATED_OBJECT
    assert client.established is False


def test_mid_object_reset_does_not_close_the_session() -> None:
    """
    RESET_STREAM による途中終了はプロトコル違反にしないことを確認する。

    draft-ietf-moq-transport-23 §11.3 (Subgroup Streams) の途中終了の検査は graceful な
    FIN に対するものであり、RESET による破棄は別経路である
    (§11.3.2 (Closing Subgroup Streams))。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    header = encode_varint(0x32) + encode_varint(1) + encode_varint(7)
    object_header = encode_varint(5) + encode_varint(10)
    client.receive_data_stream(2, header + object_header + b"part", 0x10)

    # RESET_STREAM による終端ではセッションを閉じない
    events = client.receive_data_stream_closed(2, True, 0x1)

    assert [event for event in events if event.kind == "close"] == []
    assert client.established is True


def test_empty_subgroup_fin_is_accepted() -> None:
    """
    ヘッダのみで FIN した空の Subgroup が正常に受理されることを確認する。

    配達対象のオブジェクトが 1 つも無いとき、送信側はヘッダのみを送って FIN で閉じる
    (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams))。受信側はこれを
    プロトコル違反にしてはならない。
    """
    client, server = _setup()
    _subscribe_round_trip(client, server, 4)

    header = encode_varint(0x32) + encode_varint(1) + encode_varint(7)
    objects, events = client.receive_data_stream(2, header, 0x10)
    assert objects == []

    events = client.receive_data_stream_closed(2, False)

    assert [event for event in events if event.kind == "close"] == []
    assert client.established is True
