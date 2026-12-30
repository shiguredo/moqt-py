"""moqt-py の I/O 層と moqt-rs を接続する実通信テスト。"""

import asyncio
import contextlib
import importlib
import importlib.util
import logging

import pytest
from moqt import loc, moqt
from moqt.moq import (
    SUBGROUP_ID_MODE_EXPLICIT,
    SUBGROUP_ID_MODE_FIRST_OBJECT_ID,
    SUBGROUP_ID_MODE_ZERO,
    Client,
    Fetch,
    MOQTObject,
    NativeEvent,
    PeerGoaway,
    Publication,
    Subscription,
    Transport,
)
from moqt.moq._io import TransportClosedError
from moqt.moq._runtime import (
    GROUP_ORDER_ASCENDING,
    GROUP_ORDER_DESCENDING,
    MOQTError,
    Runtime,
)
from moqt.moq.testing import (
    QUIC_SESSION_ID,
    ClientFactory,
    FetchRequest,
    FetchResponse,
    MOQTPair,
    PublisherRequest,
    Server,
    ServerSession,
    SubscriptionRequest,
    collect_objects,
    wait_until,
)

# テストで使う Track
NAMESPACE = [b"moqt-py", b"test"]
TRACK_NAME = b"video"
TRACK_ALIAS = 1

# オブジェクトの待ち合わせの上限秒数
OBJECT_TIMEOUT = 5.0


async def _send_object(
    publication: Publication,
    kind: str,
    payload: bytes,
    status: int | None = None,
) -> None:
    """subgroup とデータグラムのどちらかの経路でオブジェクトを送る。"""
    if kind == "subgroup":
        await publication.send_object(1, 0, payload, status=status)
    else:
        await publication.send_datagram(1, 0, payload, status=status)


async def _take_objects(subscription: Subscription, count: int) -> list[MOQTObject]:
    """subscription から指定件数のオブジェクトを取り出す。"""
    return await collect_objects(subscription.objects(), count, OBJECT_TIMEOUT)


async def _take_objects_or_report(
    subscription: Subscription,
    count: int,
    client: Client,
) -> list[MOQTObject]:
    """subscription から指定件数のオブジェクトを取り出す。

    取り出せなかった場合は、原因の切り分けに必要な session の状態 (接続が確立して
    いるか、購読がどの状態か) を添えて失敗させる。接続確立や購読の状態と無関係に
    オブジェクトだけが届かない事象を切り分けるために使う。
    """
    try:
        return await collect_objects(subscription.objects(), count, OBJECT_TIMEOUT)
    except TimeoutError as error:
        raise AssertionError(
            "object did not arrive: "
            f"established={client.established} "
            f"subscription={client.subscription_state(subscription.request_id)!r}"
        ) from error


async def _take_objects_until_end(subscription: Subscription) -> list[MOQTObject]:
    """subscription が終了するまでオブジェクトを取り出す。"""
    return [item async for item in subscription.objects()]


async def _take_objects_in_group(
    subscription: Subscription,
    group_id: int,
    limit: int = 4,
) -> list[MOQTObject]:
    """指定した Group ID のオブジェクトが届くまで取り出す。

    reset と競合したオブジェクトは破棄されることもあれば届くこともある
    (RESET_STREAM は送信側の操作であり、到着済みのデータは取り消せない)。
    reset の後に送ったオブジェクトが届いたことを確かめるために使う。
    """
    collected: list[MOQTObject] = []
    async for item in subscription.objects():
        collected.append(item)
        if item.group_id == group_id:
            return collected
        if len(collected) >= limit:
            break
    return collected


async def _take_fetch_objects(fetch: Fetch, count: int) -> list[MOQTObject]:
    """fetch から指定件数のオブジェクトを取り出す。"""
    return await collect_objects(fetch.objects(), count, OBJECT_TIMEOUT)


async def _take_fetch_ranges(fetch: Fetch, count: int) -> list[tuple[str, int, int]]:
    """fetch から指定件数の End of Range を取り出す。"""
    return await collect_objects(fetch.ranges(), count, OBJECT_TIMEOUT)


def _range_filter(
    set_id: int,
    start: int,
    end: int,
    property_type: int | None = None,
) -> bytes:
    """Range Filter 1 個分のパラメータ値を作る。

    フィルタ本体は
    `SetID (8 bits) | [Property Type (vi64)] | Start Delta (vi64) | End Delta (vi64)`
    の形である。Property Type を持つのは OBJECT_PROPERTY_FILTER と
    TRACK_PROPERTY_FILTER だけである
    (draft-ietf-moq-transport-23 §3.3.2 (Range Filters))。

    パラメータの値は長さプレフィックスを含むエンコード済みの形なので、本体の前に
    Length (vi64) を付けて返す
    (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))。
    """
    body = bytes([set_id])
    if property_type is not None:
        body += moqt.encode_varint(property_type)
    body += moqt.encode_varint(start)
    body += moqt.encode_varint(end - start)
    return moqt.encode_varint(len(body)) + body


def _object_properties(timestamp: int) -> bytes:
    """LOC の TIMESTAMP だけを持つ Object Properties を作る。"""
    properties = loc.Properties()
    properties.add(loc.TIMESTAMP, timestamp)
    return properties.encode()


async def test_client_and_server_exchange_setup(
    moq_pair: MOQTPair, moq_transport: Transport
) -> None:
    """
    localhost の実接続上で MOQT SETUP が成立することを確認する。

    SETUP 交換の完了、確立した session の識別情報、接続元アドレスを検証する。
    """
    assert moq_pair.client.established
    if moq_transport is Transport.Quic:
        # QUIC 直接接続には WebTransport session が無い
        assert moq_pair.session.session_id == QUIC_SESSION_ID
    else:
        assert moq_pair.session.session_id >= 0
    assert moq_pair.session.address[0] == "127.0.0.1"
    # peer が SETUP で宣言した Setup Option が client と server の両方から見える
    # (draft-ietf-moq-transport-23 §16.4 (Setup Options))
    assert moq_pair.client.peer_setup_options[moqt.SETUP_OPTION_MOQT_IMPLEMENTATION] == b"moqt-py"
    assert (
        moq_pair.session.runtime.peer_setup_options[moqt.SETUP_OPTION_MOQT_IMPLEMENTATION]
        == b"moqt-py"
    )


async def test_object_property_filter_selects_objects_by_property(
    moq_certificates: tuple[str, str],
) -> None:
    """
    OBJECT_PROPERTY_FILTER を満たすオブジェクトだけが送信されることを確認する。

    publisher は Range Filter を評価し、条件を満たさないオブジェクトを送らない
    (draft-ietf-moq-transport-23 §3.3.3 (Combining Filters))。評価には
    Object Properties が要る (§11.1.2 (Object Properties))。
    subscriber が Range Filter を送るには publisher が SETUP で MAX_FILTER_RANGES を
    宣言している必要がある (§9.1.6 (MAX FILTER RANGES))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        setup_options={moqt.SETUP_OPTION_MAX_FILTER_RANGES: 8},
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        published: list[Publication] = []

        async def on_subscribe(request: SubscriptionRequest) -> None:
            published.append(await request.subscribe_ok(TRACK_ALIAS))

        server.on_subscribe(on_subscribe)
        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            verify_peer=False,
        )
        await client.connect()

        # TIMESTAMP が 100 のオブジェクトだけを要求する
        subscription = await client.subscribe(
            NAMESPACE,
            TRACK_NAME,
            {moqt.PARAM_OBJECT_PROPERTY_FILTER: _range_filter(0, 100, 100, loc.TIMESTAMP)},
        )
        await wait_until(lambda: bool(published))

        # 条件を満たさないオブジェクトを先に送る。フィルタが効いていれば届かない
        await published[0].send_object(1, 0, b"mismatch", properties_data=_object_properties(200))
        await published[0].send_object(1, 1, b"match", properties_data=_object_properties(100))

        received = await collect_objects(subscription.objects(), 1, OBJECT_TIMEOUT)
        assert received[0].payload == b"match"
        assert received[0].object_id == 1
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_fetch_object_property_filter_uses_the_object_context(
    moq_certificates: tuple[str, str],
) -> None:
    """
    FETCH の Range Filter が Object Properties を含む文脈で評価されることを確認する。

    publisher は Range Filter を満たさないオブジェクトを送信しない
    (draft-ietf-moq-transport-23 §3.3.3 (Combining Filters))。FETCH 応答では
    OBJECT_PROPERTY_FILTER を Object Properties で評価するため、状態機械へ
    Object Properties を渡す必要がある (§11.1.2 (Object Properties))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        setup_options={moqt.SETUP_OPTION_MAX_FILTER_RANGES: 8},
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        responses: list[FetchResponse] = []

        async def on_fetch(request: FetchRequest) -> None:
            response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (1, 2)})
            responses.append(response)
            # 条件を満たさないオブジェクトを先に送る。フィルタが効いていれば送られない
            await response.send_object(1, 0, b"mismatch", properties_data=_object_properties(200))
            await response.send_object(1, 1, b"match", properties_data=_object_properties(100))
            await response.close()

        server.on_fetch(on_fetch)
        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            verify_peer=False,
        )
        await client.connect()

        # TIMESTAMP が 100 のオブジェクトだけを要求する
        fetch = await client.fetch(
            NAMESPACE,
            TRACK_NAME,
            {moqt.PARAM_OBJECT_PROPERTY_FILTER: _range_filter(0, 100, 100, loc.TIMESTAMP)},
        )
        await wait_until(lambda: bool(responses))

        received = await _take_fetch_objects(fetch, 1)

        assert [(item.group_id, item.object_id, item.payload) for item in received] == [
            (1, 1, b"match")
        ]
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_subscribe_carries_all_authorization_token_kinds(
    moq_certificates: tuple[str, str],
) -> None:
    """
    AUTHORIZATION_TOKEN の 4 種が購読パラメータとして往復することを確認する。

    種別は draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression) の
    DELETE / REGISTER / USE_ALIAS / USE_VALUE である。同じメッセージ内の Token は
    alias 解決後の (Token Type, Token Value) が一意でなければならないため、
    USE_ALIAS は直前のメッセージで REGISTER した alias を参照する。既存の
    `(token_type, token_value)` タプルも USE_VALUE として受け付け続ける。
    """
    certfile, keyfile = moq_certificates
    # REGISTER を受ける側は MAX_AUTH_TOKEN_CACHE_SIZE を宣言しなければ REGISTER を
    # 受理できない。上限は Token 1 件あたり 16 バイト + Token Value のバイト数で
    # 数える (draft-ietf-moq-transport-23 §9.1.3 (MAX_AUTH_TOKEN_CACHE_SIZE))。
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        setup_options={moqt.SETUP_OPTION_MAX_AUTH_TOKEN_CACHE_SIZE: 4096},
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        requests: list[SubscriptionRequest] = []

        async def on_subscribe(request: SubscriptionRequest) -> None:
            requests.append(request)
            # 同じ Track Alias を別の Track へ再利用できないため、購読ごとに変える
            await request.subscribe_ok(len(requests))

        server.on_subscribe(on_subscribe)
        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            verify_peer=False,
        )
        await client.connect()

        # 同一メッセージ内の AUTHORIZATION_TOKEN は、alias 解決後の (Token Type,
        # Token Value) が一意でなければならない
        # (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
        # 同じメッセージで REGISTER した alias を USE_ALIAS で参照すると解決後の値が
        # 重複するため、USE_ALIAS は次のメッセージで送る。
        tokens: list[dict[str, object]] = [
            {"kind": "delete", "alias": 9},
            {"kind": "register", "alias": 3, "token_type": 1, "token_value": b"registered"},
            {"kind": "use_value", "token_type": 2, "token_value": b"value"},
        ]
        await client.subscribe(NAMESPACE, TRACK_NAME, {moqt.PARAM_AUTHORIZATION_TOKEN: tokens})
        await wait_until(lambda: bool(requests))

        # 受信側でも alias / token_type / token_value まで復元される
        received = moqt.MessageParameters(requests[0].parameters).authorization_tokens()
        assert received == tokens

        # 前のメッセージで REGISTER した alias を USE_ALIAS で参照できる
        use_alias: list[dict[str, object]] = [{"kind": "use_alias", "alias": 3}]
        await client.subscribe(NAMESPACE, b"video", {moqt.PARAM_AUTHORIZATION_TOKEN: use_alias})
        await wait_until(lambda: len(requests) == 2)

        received = moqt.MessageParameters(requests[1].parameters).authorization_tokens()
        assert received == use_alias

        # タプル表現は USE_VALUE として扱われる
        await client.subscribe(
            NAMESPACE, b"audio", {moqt.PARAM_AUTHORIZATION_TOKEN: (4, b"legacy")}
        )
        await wait_until(lambda: len(requests) == 3)

        assert moqt.MessageParameters(requests[2].parameters).authorization_tokens() == [
            {"kind": "use_value", "token_type": 4, "token_value": b"legacy"}
        ]
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_two_clients_connect_to_one_server(moq_client_factory: ClientFactory) -> None:
    """
    同じ server へ 2 本の client を接続できることを確認する。

    `moq_client_factory` が返す factory を繰り返し呼び、それぞれの接続で
    MOQT SETUP が成立することを検証する。
    """
    first: Client = await moq_client_factory()
    second: Client = await moq_client_factory()

    try:
        assert first.established
        assert second.established
    finally:
        await first.close()
        await second.close()


async def test_subscribe_and_receive_objects_over_subgroup(moq_pair: MOQTPair) -> None:
    """
    SUBSCRIBE / SUBSCRIBE_OK と subgroup ストリームのオブジェクト配送を確認する。

    client が購読し、server が同じ group のオブジェクトを 2 件送る。受信側で
    Group ID と Object ID が送信側と一致することを検証する。
    """
    subscribe_requests: list[SubscriptionRequest] = []
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        subscribe_requests.append(request)
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    assert subscription.track_alias == TRACK_ALIAS
    await wait_until(lambda: bool(published))
    assert len(subscribe_requests) == 1
    assert subscribe_requests[0].namespace == tuple(NAMESPACE)
    assert subscribe_requests[0].track_name == TRACK_NAME

    publication = published[0]
    await publication.send_object(3, 0, b"first")
    await publication.send_object(3, 1, b"second")

    received = await _take_objects(subscription, 2)

    assert [item.group_id for item in received] == [3, 3]
    assert [item.object_id for item in received] == [0, 1]
    assert [item.payload for item in received] == [b"first", b"second"]


async def test_objects_in_a_second_group_are_delivered(moq_pair: MOQTPair) -> None:
    """
    同じ subscription で Group を進めてもオブジェクトが届くことを確認する。

    subgroup ストリームの最初のオブジェクトの Object ID は絶対値であり、直前の Group の
    Object ID を基準にした差分ではない
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    publication = published[0]
    await publication.send_object(1, 0, b"first")
    await publication.send_object(1, 1, b"second")
    # Group を進めると新しい subgroup ストリームが開き、Object ID は絶対値に戻る
    await publication.send_object(2, 0, b"third")

    received = await _take_objects(subscription, 3)

    # Group 1 と Group 2 は別の subgroup ストリームであり、ストリーム間の到着順は
    # 保証されない。同じストリーム内の Object の順序だけを Group ごとに検証する。
    by_group: dict[int, list[tuple[int, bytes]]] = {}
    for item in received:
        by_group.setdefault(item.group_id, []).append((item.object_id, item.payload))
    assert by_group == {
        1: [(0, b"first"), (1, b"second")],
        2: [(0, b"third")],
    }


async def test_subscription_ends_when_publisher_closes_just_after_subscribe_ok(
    moq_pair: MOQTPair,
) -> None:
    """
    publisher が SUBSCRIBE_OK の直後に PUBLISH_DONE と FIN を送っても購読が終了することを
    確認する。

    状態機械が SUBSCRIBE_OK を処理してから `Client.subscribe` が購読を登録するまでの間に
    PUBLISH_DONE と RequestTerminated が届くと、終了通知を購読へ渡せず
    `Subscription.objects()` が終わらないまま残る。終了通知は購読の登録時に反映しなければ
    ならない。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        publication = await request.subscribe_ok(TRACK_ALIAS)
        await publication.send_object(1, 0, b"hello")
        await publication.close()
        published.append(publication)

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 購読が終了しなければ wait_for が TimeoutError になる
    received = await asyncio.wait_for(_take_objects_until_end(subscription), timeout=OBJECT_TIMEOUT)

    # オブジェクトはデータストリーム、PUBLISH_DONE は request stream で届くため、
    # 両者に順序関係は無い。PUBLISH_DONE の後に届いたオブジェクトは状態機械が購読を
    # 回収した後に到着し、受理されないことがある
    assert [item.payload for item in received] in ([], [b"hello"])


async def test_object_properties_are_delivered(moq_pair: MOQTPair) -> None:
    """
    subgroup で送った Object Properties が受信側で参照できることを確認する。

    Properties は subgroup ヘッダの has_properties bit で有無が固定される。受信側では
    `MOQTObject.properties` から生バイトとして取り出し、`ObjectProperties.decode` で
    解釈する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    properties = moqt.ObjectProperties()
    properties.add(moqt.PROP_PRIOR_GROUP_ID_GAP, 3)
    await published[0].send_object(7, 0, b"with-properties", properties_data=properties.encode())

    received = await _take_objects(subscription, 1)

    assert received[0].payload == b"with-properties"
    assert received[0].properties is not None
    decoded, _consumed = moqt.ObjectProperties.decode(received[0].properties)
    assert decoded.prior_group_id_gap == 3
    assert received[0].publisher_priority is None


async def test_subgroup_properties_must_be_consistent(moq_pair: MOQTPair) -> None:
    """
    Subgroup 内で Properties の有無が変わると送信が拒否されることを確認する。

    PROPERTIES bit は Subgroup Header で固定されるため、subgroup 内の全オブジェクトが
    Properties を持つか、1 つも持たないかのどちらかでなければならない
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        # Track ごとに別の Track Alias を使う
        published.append(await request.subscribe_ok(len(published) + 1))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))
    publication = published[0]
    # 有無だけが問題なので、順序検証に意味を持たない LOC の TIMESTAMP を使う
    properties = loc.Properties()
    properties.add(loc.TIMESTAMP, 1000)

    # Properties ありで開いた subgroup へ Properties 無しのオブジェクトは送れない
    await publication.send_object(1, 0, b"with-properties", properties_data=properties.encode())
    with pytest.raises(MOQTError, match="must be consistent within a subgroup"):
        await publication.send_object(1, 1, b"without-properties")
    # 先に拒否されたオブジェクトは送られていないため、届くのは 1 件だけである
    received = await _take_objects(subscription, 1)
    assert received[0].payload == b"with-properties"

    # Properties 無しで開いた subgroup へ Properties ありのオブジェクトは送れない。
    # 同じ subscription では Properties の有無が固定されるため、別の Track を使う
    await moq_pair.client.subscribe(NAMESPACE, b"audio")
    await wait_until(lambda: len(published) == 2)
    await published[1].send_object(1, 0, b"without-properties")
    with pytest.raises(MOQTError, match="must be consistent within a subgroup"):
        await published[1].send_object(
            1, 1, b"with-properties", properties_data=properties.encode()
        )


async def test_datagram_object_properties_are_delivered(moq_pair: MOQTPair) -> None:
    """
    データグラムで送った Object Properties が受信側で参照できることを確認する。

    データグラムは subgroup ヘッダを持たないため `subgroup_id` は `None` のままである。
    Publisher Priority を指定していないため DEFAULT_PRIORITY bit が立ち、
    `publisher_priority` も `None` になる
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    properties = moqt.ObjectProperties()
    properties.add(moqt.PROP_PRIOR_GROUP_ID_GAP, 2)
    properties.add(moqt.PROP_OBJECT_DELIVERY_TIMEOUT, 1000)
    await published[0].send_datagram(9, 0, b"datagram", properties_data=properties.encode())

    received = await _take_objects(subscription, 1)

    assert received[0].payload == b"datagram"
    assert received[0].stream_id is None
    assert received[0].subgroup_id is None
    assert received[0].publisher_priority is None
    assert received[0].properties is not None
    decoded, _consumed = moqt.ObjectProperties.decode(received[0].properties)
    assert decoded.prior_group_id_gap == 2
    assert decoded.object_delivery_timeout == 1000


async def test_datagram_properties_reject_an_empty_block(moq_pair: MOQTPair) -> None:
    """
    Properties Length = 0 のデータグラムを送信前に拒否することを確認する。

    データグラムの Properties は `Properties Length | Key-Value-Pairs` の生バイト列で
    あり、長さ 0 はプロトコル違反である
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    空の `ObjectProperties` をエンコードした結果がそのまま長さ 0 のブロックになる。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 空のプロパティ集合は Properties Length = 0 の 1 バイトになる
    empty = moqt.ObjectProperties().encode()
    assert empty == b"\x00"

    with pytest.raises(MOQTError, match="datagram properties length 0"):
        await published[0].send_datagram(1, 0, b"payload", properties_data=empty)


async def test_properties_reject_a_length_mismatch(moq_pair: MOQTPair) -> None:
    """
    Properties Length と実データ長が食い違うブロックを拒否することを確認する。

    Properties は `Properties Length | Key-Value-Pairs` であり、宣言長は後続の
    バイト数と一致しなければならない
    (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
    長さを書き直して送ると、呼び出し側が渡したバイト列と wire が食い違う。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 宣言長 5 に対して実データが 2 バイトしかないブロック
    broken = b"\x05\x01\x02"

    with pytest.raises(MOQTError, match="does not match the actual data length"):
        await published[0].send_datagram(1, 0, b"datagram", properties_data=broken)

    # subgroup も同じ正規化を使うため、同じブロックを拒否する
    with pytest.raises(MOQTError, match="does not match the actual data length"):
        await published[0].send_object(1, 0, b"object", properties_data=broken)


async def test_datagram_properties_reject_a_non_normal_status(moq_pair: MOQTPair) -> None:
    """
    非 Normal の Object Status に Properties を付けたデータグラムを拒否することを確認する。

    Properties を持てるのは Normal status のオブジェクトだけである
    (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
    拒否したデータグラムは送られないため、購読側には何も届かない。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    properties = moqt.ObjectProperties()
    properties.add(moqt.PROP_PRIOR_GROUP_ID_GAP, 2)

    with pytest.raises(MOQTError, match="properties on non-Normal status object"):
        await published[0].send_datagram(
            1,
            0,
            b"",
            properties_data=properties.encode(),
            status=moqt.OBJECT_STATUS_END_OF_GROUP,
        )

    # 拒否したあとも同じセッションで送信できる
    await published[0].send_datagram(1, 1, b"after-rejection")
    received = await _take_objects(subscription, 1)
    assert received[0].payload == b"after-rejection"


async def test_datagram_publisher_priority_is_delivered(moq_pair: MOQTPair) -> None:
    """
    データグラムが運ぶ Publisher Priority が受信側で参照できることを確認する。

    DEFAULT_PRIORITY bit が立っていないデータグラムは Publisher Priority を明示して
    おり、その値が `MOQTObject.publisher_priority` に入る。bit が立っている
    データグラムは購読を確立した制御メッセージの優先度を継承するため `None` になる
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 優先度を明示したデータグラムは値がそのまま届く
    await published[0].send_datagram(1, 0, b"explicit", publisher_priority=10)
    explicit = await _take_objects(subscription, 1)

    assert explicit[0].payload == b"explicit"
    assert explicit[0].publisher_priority == 10

    # 優先度を省略したデータグラムは DEFAULT_PRIORITY bit が立ち、値を持たない
    await published[0].send_datagram(1, 1, b"default")
    default = await _take_objects(subscription, 1)

    assert default[0].payload == b"default"
    assert default[0].publisher_priority is None


async def test_client_publish_and_object_delivery(moq_pair: MOQTPair) -> None:
    """
    client が PUBLISH で配信し、送ったオブジェクトが server へ届くことを確認する。

    PUBLISH の応答は REQUEST_OK であり、SUBSCRIBE_OK とは異なり Track Alias を
    運ばない。server は peer が通知した Track Alias をそのまま使う。
    """
    accepted: list[PublisherRequest] = []

    async def on_publish(request: PublisherRequest) -> None:
        accepted.append(request)
        await request.accept()

    moq_pair.server.on_publish(on_publish)

    publication = await moq_pair.client.publish(NAMESPACE, TRACK_NAME, TRACK_ALIAS)
    await wait_until(lambda: bool(accepted))

    assert accepted[0].namespace == tuple(NAMESPACE)
    assert accepted[0].track_name == TRACK_NAME
    assert accepted[0].track_alias == TRACK_ALIAS

    await publication.send_object(1, 0, b"published")
    await publication.send_datagram(1, 1, b"datagram-published")
    await publication.close()


async def test_session_timeouts_can_be_configured(
    moq_client_factory: ClientFactory,
) -> None:
    """
    セッションのタイムアウトを設定しても通常の通信が成立することを確認する。

    タイムアウトは peer の停止を検出する期限であり、既定では無効である
    (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    """
    client = await moq_client_factory(
        control_message_timeout=5.0,
        data_stream_timeout=5.0,
    )

    assert client.established


async def test_data_stream_timeout_sends_stop_sending(
    moq_server: Server,
    moq_client_factory: ClientFactory,
) -> None:
    """
    受信中のデータストリームが期限切れになったとき、そのストリームだけを止めることを
    確認する。

    状態機械は open な受信ストリームで新しい Object を待つ期限に達すると、購読を
    生かしたままそのストリームへ STOP_SENDING を送る。DATA_STREAM_TIMEOUT (0x12) の
    期限切れに対する措置は STOP_SENDING か購読の終了であり、他の Group のストリームは
    通常どおり受信する (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes) /
    §11.3.2 (Closing Subgroup Streams))。STOP_SENDING のコードは DATA_STREAM_TIMEOUT に
    対応するストリームリセットコードが無いため CANCELLED (0x1) になる
    (§12.5 (Stream Reset Error Codes))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_server.on_subscribe(on_subscribe)

    # 期限を短くして、受信ストリームが止まるまでテストが待てるようにする
    client = await moq_client_factory(data_stream_timeout=0.2)

    stops: list[tuple[int | None, int | None]] = []
    closed: list[tuple[int, str]] = []

    async def on_event(event: NativeEvent) -> None:
        if event.kind == "stop_sending_data_stream":
            stops.append((event.stream_id, event.code))
        elif event.kind == "close":
            closed.append((int(event.code or 0), str(event.reason or "")))

    client.on_event(on_event)

    subscription = await client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # Object を 1 件だけ送る。続きを送らないため、受信ストリームは open のまま
    # 新しい Object を待ち続け、期限に達する
    await published[0].send_object(1, 0, b"first")
    received = await subscription.objects().__anext__()
    assert received.payload == b"first"

    await wait_until(lambda: bool(stops))
    assert stops[0][1] == moqt.STREAM_CANCELLED

    # 期限切れはセッションの終了ではなくストリームの停止であり、購読は生きたままである
    assert client.established
    assert closed == []

    # 新しい Group の Object は通常どおり届く
    await published[0].send_object(2, 0, b"second")
    received = await subscription.objects().__anext__()
    assert received.payload == b"second"


async def test_qmux_data_stream_timeout_sends_stop_sending(
    moq_certificates: tuple[str, str],
) -> None:
    """
    QMux でも受信中のデータストリームが期限切れになったとき、そのストリームだけを
    止めることを確認する。

    状態機械は open な受信ストリームで新しい Object を待つ期限に達すると、そのストリームへ
    STOP_SENDING を送る。QMux では qmux-rs のストリーム API が RESET_STREAM と
    STOP_SENDING を扱う。両者は QMux でも QUIC のフレームとして規定されており、
    MOQT のストリームはそのまま対応する
    (draft-nandakumar-moq-qmux-moqt-00 §4.1 (Stream Mapping) /
    draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        transport=Transport.Qmux,
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        published: list[Publication] = []

        async def on_subscribe(request: SubscriptionRequest) -> None:
            published.append(await request.subscribe_ok(TRACK_ALIAS))

        server.on_subscribe(on_subscribe)

        # 期限を短くして、受信ストリームが止まるまでテストが待てるようにする
        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            transport=Transport.Qmux,
            verify_peer=False,
            data_stream_timeout=0.2,
        )

        stops: list[tuple[int | None, int | None]] = []
        closed: list[tuple[int, str]] = []

        async def on_event(event: NativeEvent) -> None:
            if event.kind == "stop_sending_data_stream":
                stops.append((event.stream_id, event.code))
            elif event.kind == "close":
                closed.append((int(event.code or 0), str(event.reason or "")))

        client.on_event(on_event)
        await client.connect()

        subscription = await client.subscribe(NAMESPACE, TRACK_NAME)
        await wait_until(lambda: bool(published))

        # Object を 1 件だけ送る。続きを送らないため、受信ストリームは open のまま
        # 新しい Object を待ち続け、期限に達する
        await published[0].send_object(1, 0, b"first")
        received = await subscription.objects().__anext__()
        assert received.payload == b"first"

        await wait_until(lambda: bool(stops))
        assert stops[0][1] == moqt.STREAM_CANCELLED

        # 期限切れはセッションの終了ではなくストリームの停止である
        assert client.established
        assert closed == []
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


@pytest.mark.parametrize(
    "transport",
    [
        Transport.WebTransportOverHTTP2,
        Transport.WebTransportOverHTTP3,
        Transport.Quic,
        Transport.Qmux,
    ],
    ids=["wt-h2", "wt-h3", "quic", "qmux"],
)
async def test_received_stop_sending_marks_the_subgroup_stopped(
    transport: Transport,
    moq_certificates: tuple[str, str],
) -> None:
    """
    購読者がデータストリームの送信停止を要求すると、publisher がその Subgroup を
    再オープン禁止として記録することを確認する。

    ピアからの STOP_SENDING は接続方式によらず状態機械へ渡される。subgroup stream への
    STOP_SENDING は再オープン禁止として記録され、PAUSED を解除する
    REQUEST_UPDATE が受理されるまで解除されない
    (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        transport=transport,
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        sessions: list[ServerSession] = []
        established = asyncio.Event()
        published: list[Publication] = []

        async def on_session_established(session: ServerSession) -> None:
            sessions.append(session)
            established.set()

        async def on_subscribe(request: SubscriptionRequest) -> None:
            published.append(await request.subscribe_ok(TRACK_ALIAS))

        server.on_session_established(on_session_established)
        server.on_subscribe(on_subscribe)

        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            transport=transport,
            verify_peer=False,
        )
        await client.connect()
        await asyncio.wait_for(established.wait(), timeout=OBJECT_TIMEOUT)

        subscription = await client.subscribe(NAMESPACE, TRACK_NAME)
        await wait_until(lambda: bool(published))
        await published[0].send_object(1, 0, b"first")
        received = await subscription.objects().__anext__()
        assert received.stream_id is not None

        # 購読者が受信中のストリームへ送信停止を要求する
        runtime = sessions[0].runtime
        await client.stop_sending_stream(received.stream_id, moqt.STREAM_CANCELLED)

        # publisher 側の状態機械が cancel を記録するまで待つ
        await wait_until(
            lambda: (
                runtime.stopped_outgoing_subgroup_error_code(
                    subscription.request_id, TRACK_ALIAS, received.group_id, 0
                )
                != (False, None)
            )
        )
        assert runtime.stopped_outgoing_subgroup_error_code(
            subscription.request_id, TRACK_ALIAS, received.group_id, 0
        ) == (True, moqt.STREAM_CANCELLED)
        # 購読は生きたままである
        assert client.established
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


@pytest.mark.parametrize(
    "transport",
    [
        Transport.WebTransportOverHTTP2,
        Transport.WebTransportOverHTTP3,
        Transport.Quic,
        Transport.Qmux,
    ],
    ids=["wt-h2", "wt-h3", "quic", "qmux"],
)
async def test_received_stop_sending_terminates_the_fetch(
    transport: Transport,
    moq_certificates: tuple[str, str],
) -> None:
    """
    購読者が fetch stream の送信停止を要求すると、publisher の fetch が終端することを
    確認する。

    fetch stream への STOP_SENDING は、仕様が bidi request stream と uni data stream の
    reset を MUST と定める経路である。状態機械は受信した cancel を fetch の終端として
    扱い、request stream の reset を指示する
    (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        transport=transport,
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        sessions: list[ServerSession] = []
        established = asyncio.Event()

        async def on_session_established(session: ServerSession) -> None:
            sessions.append(session)
            established.set()

        async def on_fetch(request: FetchRequest) -> None:
            # 応答は閉じない。購読者の送信停止要求で終端させる
            response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (5, 0)})
            await response.send_object(5, 0, b"fetched")

        server.on_session_established(on_session_established)
        server.on_fetch(on_fetch)

        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            transport=transport,
            verify_peer=False,
        )
        await client.connect()
        await asyncio.wait_for(established.wait(), timeout=OBJECT_TIMEOUT)

        fetch = await client.fetch(NAMESPACE, TRACK_NAME)
        received = await _take_fetch_objects(fetch, 1)
        stream_id = received[0].stream_id
        assert stream_id is not None

        # 購読者が fetch stream へ送信停止を要求する
        runtime = sessions[0].runtime
        await client.stop_sending_stream(stream_id, moqt.STREAM_CANCELLED)

        # publisher 側の状態機械が fetch を終端するまで待つ
        await wait_until(
            lambda: (runtime.fetch_state(fetch.request_id) or {}).get("state") == "terminated"
        )
        entry = runtime.fetch_state(fetch.request_id)
        assert entry is not None
        assert entry["state"] == "terminated"
        assert entry["my_role"] == "publisher"
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_session_state_accessors_report_the_live_session(
    moq_certificates: tuple[str, str],
) -> None:
    """
    確立したセッションの内部状態を高レベル API から照会できることを確認する。

    peer が SETUP で宣言した値はキャッシュせず状態機械から都度取得する。購読と fetch の
    状態は Request ID をキーにした辞書で返り、GOAWAY の drain を妨げている request も
    参照できる (draft-ietf-moq-transport-23 §9.1.3 (MAX_AUTH_TOKEN_CACHE_SIZE) /
    §6.6.1 (Graceful Session Migration))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        setup_options={moqt.SETUP_OPTION_MAX_AUTH_TOKEN_CACHE_SIZE: 1024},
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        sessions: list[ServerSession] = []
        established = asyncio.Event()
        published: list[Publication] = []
        fetched = asyncio.Event()

        async def on_session_established(session: ServerSession) -> None:
            sessions.append(session)
            established.set()

        async def on_subscribe(request: SubscriptionRequest) -> None:
            published.append(await request.subscribe_ok(TRACK_ALIAS))

        async def on_fetch(request: FetchRequest) -> None:
            response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (0, 0)})
            await response.close()
            fetched.set()

        server.on_session_established(on_session_established)
        server.on_subscribe(on_subscribe)
        server.on_fetch(on_fetch)

        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            verify_peer=False,
        )
        await client.connect()
        await asyncio.wait_for(established.wait(), timeout=OBJECT_TIMEOUT)

        # client から見た peer (server) の宣言値であり、SETUP の値がそのまま読める
        assert client.peer_max_auth_token_cache_size == 1024
        # server から見た peer (client) の宣言値は無いため 0 になる
        assert sessions[0].peer_max_auth_token_cache_size == 0

        # alias の保持期間は設定した値が読める
        client.set_peer_alias_retention_ms(2000)
        assert client.peer_alias_retention_ms == 2000

        # 購読が無い状態では fill fetch stream も drain も残っていない
        assert sessions[0].runtime.open_outgoing_fill_stream_count(0) == 0
        assert client.goaway_drain_ready is True

        # 購読を確立すると状態機械の subscription が観測できる
        subscription = await client.subscribe(NAMESPACE, TRACK_NAME)
        await wait_until(lambda: bool(published))

        entry = client.subscription_state(subscription.request_id)
        assert entry is not None
        assert entry["state"] == "established"
        assert entry["track_alias"] == TRACK_ALIAS
        assert entry["namespace"] == NAMESPACE
        assert entry["track_name"] == TRACK_NAME
        assert entry["my_role"] == "subscriber"
        assert entry["paused"] is False
        assert client.subscriptions() == {subscription.request_id: entry}
        # 保持していない Request ID は取得できない
        assert client.subscription_state(subscription.request_id + 100) is None

        # 同じ subscription が publisher 側からは publisher として見える
        publisher_entry = sessions[0].subscription_state(subscription.request_id)
        assert publisher_entry is not None
        assert publisher_entry["my_role"] == "publisher"

        # 確立中の購読は GOAWAY の drain を妨げる
        assert client.goaway_drain_ready is False
        assert client.goaway_drain_snapshot()["blocking_subscription_request_ids"] == [
            subscription.request_id
        ]

        # 購読を終了すると drain が完了する
        await subscription.close()
        await wait_until(lambda: client.goaway_drain_ready)
        assert client.goaway_drain_snapshot()["blocking_subscription_request_ids"] == []
        # 照会はセッションを終わらせない
        assert client.established is True

        # fetch を確立すると fetch の状態も観測できる
        fetch = await client.fetch(NAMESPACE, b"fetched")
        await asyncio.wait_for(fetched.wait(), timeout=OBJECT_TIMEOUT)

        fetch_entry = client.fetch_state(fetch.request_id)
        assert fetch_entry is not None
        assert fetch_entry["my_role"] == "subscriber"
        assert fetch_entry["track_name"] == b"fetched"
        assert client.fetches() == {fetch.request_id: fetch_entry}
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_server_goaway_is_notified_to_the_client(moq_pair: MOQTPair) -> None:
    """
    server の GOAWAY が client へ通知されることを確認する。

    受信した GOAWAY は `Client.peer_goaway` と `Client.on_goaway` の両方から
    参照できる。移行先が通知された場合はアプリが新しいセッションへ接続し直す。
    """
    received: list[PeerGoaway] = []

    async def on_goaway(info: PeerGoaway) -> None:
        received.append(info)

    moq_pair.client.on_goaway(on_goaway)
    await moq_pair.session.goaway(timeout=0)

    await wait_until(lambda: bool(received))
    assert received[0].timeout == 0
    assert moq_pair.client.peer_goaway is not None


async def test_server_goaway_carries_a_new_session_uri(moq_pair: MOQTPair) -> None:
    """
    server の GOAWAY が移行先のセッション URI を運ぶことを確認する。

    セッションを閉じる側は `new_session_uri` で移行先を通知でき、受け取った側は
    `Client.peer_goaway` から URI を復元する
    (draft-ietf-moq-transport-23 §9.2 (GOAWAY))。
    """
    received: list[PeerGoaway] = []

    async def on_goaway(info: PeerGoaway) -> None:
        received.append(info)

    moq_pair.client.on_goaway(on_goaway)
    uri = b"https://example.com/webtransport"
    await moq_pair.session.goaway(timeout=5000, new_session_uri=uri)

    await wait_until(lambda: bool(received))
    assert received[0].new_session_uri == uri
    assert received[0].timeout == 5000
    peer_goaway = moq_pair.client.peer_goaway
    assert peer_goaway is not None
    assert peer_goaway.new_session_uri == uri


async def test_goaway_rejects_a_new_session_uri_beyond_the_length_limit(
    moq_pair: MOQTPair,
) -> None:
    """
    長さ上限を超える new session URI を GOAWAY が送信前に拒否することを確認する。

    上限は `MAX_NEW_SESSION_URI_LENGTH` であり、上限ちょうどの URI は送信できる
    (draft-ietf-moq-transport-23 §9.2 (GOAWAY))。
    """
    received: list[PeerGoaway] = []

    async def on_goaway(info: PeerGoaway) -> None:
        received.append(info)

    moq_pair.client.on_goaway(on_goaway)
    too_long = b"a" * (moqt.MAX_NEW_SESSION_URI_LENGTH + 1)

    # server からも client からも拒否される
    with pytest.raises(MOQTError, match="new_session_uri"):
        await moq_pair.session.goaway(timeout=0, new_session_uri=too_long)
    with pytest.raises(MOQTError, match="new_session_uri"):
        await moq_pair.client.goaway(timeout=0, new_session_uri=too_long)

    # 拒否された GOAWAY は送信されていない
    assert moq_pair.client.peer_goaway is None
    assert moq_pair.client.established is True

    # 上限ちょうどの URI は送信でき、そのまま相手へ届く
    uri = b"a" * moqt.MAX_NEW_SESSION_URI_LENGTH
    await moq_pair.session.goaway(timeout=0, new_session_uri=uri)

    await wait_until(lambda: bool(received))
    assert received[0].new_session_uri == uri


async def test_request_update_is_accepted_by_the_peer(moq_pair: MOQTPair) -> None:
    """
    REQUEST_UPDATE に peer が REQUEST_OK で応答することを確認する。

    購読の sender である client が同じ request stream へ REQUEST_UPDATE を書き、
    server が応答する。応答を待たずに戻る実装ではこのテストがタイムアウトする。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # PAUSED (uint8) を付けた更新を送り、応答が返ることを確認する
    await asyncio.wait_for(
        subscription.request_update({moqt.PARAM_PAUSED: 1}),
        timeout=OBJECT_TIMEOUT,
    )


async def test_object_published_right_after_subscribe_ok_is_delivered(moq_pair: MOQTPair) -> None:
    """
    SUBSCRIBE_OK の直後に送ったオブジェクトが取りこぼされないことを確認する。

    data stream は Request ID ではなく Track Alias で購読を特定する。状態機械が
    SUBSCRIBE_OK を処理してから client が購読を登録するまでの間に届いた
    オブジェクトも、購読が確定した時点で渡さなければならない。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        # 応答と同じコールバックの中で送る。購読の登録が追いついていない間に
        # 届く可能性がある最も早いタイミングである
        publication = await request.subscribe_ok(TRACK_ALIAS)
        published.append(publication)
        await publication.send_object(1, 0, b"immediate")
        await publication.send_object(1, 1, b"immediate-2")

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)

    received = await _take_objects(subscription, 2)

    assert [item.payload for item in received] == [b"immediate", b"immediate-2"]


async def test_datagram_published_right_after_subscribe_ok_is_delivered(
    moq_pair: MOQTPair,
) -> None:
    """
    SUBSCRIBE_OK の直後に送ったデータグラムが取りこぼされないことを確認する。

    データグラムも SUBSCRIBE_OK と別の経路で届く。subscriber が SUBSCRIBE_OK を処理して
    Track Alias を購読へ紐づけるより先に届いたデータグラムも、購読が確定した時点で
    渡さなければならない。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        # 応答と同じコールバックの中で送る。購読の登録が追いついていない間に
        # 届く可能性がある最も早いタイミングである
        publication = await request.subscribe_ok(TRACK_ALIAS)
        published.append(publication)
        await publication.send_datagram(1, 0, b"immediate")

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)

    received = await _take_objects(subscription, 1)

    assert [item.payload for item in received] == [b"immediate"]


@pytest.mark.parametrize(
    "payload_size",
    [0, 127, 128, 16383, 16384],
    ids=["empty", "1byte-max", "2byte-min", "2byte-max", "3byte-min"],
)
async def test_subgroup_object_payload_length_boundaries(
    moq_pair: MOQTPair,
    payload_size: int,
) -> None:
    """
    ペイロード長が vi64 のエンコード長の境界にあっても配送できることを確認する。

    vi64 は先頭バイトの leading-1-bits が長さを決めるため、1 バイトで表せるのは
    0-127、2 バイトで表せるのは 0-16383 である
    (draft-ietf-moq-transport-23 §8.1 (Variable-Length Integers) Table 3)。

    ペイロード長 0 のオブジェクトは Object Status を明示する必要がある
    (draft-ietf-moq-transport-23 §11.1.1 (Object Status))。境界をまたぐ長さで
    subgroup オブジェクトを送り、受信側が同じバイト列を得られることを検証する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    payload = bytes(range(256)) * (payload_size // 256) + bytes(range(payload_size % 256))
    assert len(payload) == payload_size
    await published[0].send_object(1, 0, payload)

    received = await _take_objects(subscription, 1)

    assert len(received) == 1
    assert received[0].payload == payload


@pytest.mark.parametrize(
    ("subgroup_id", "publisher_priority", "end_of_group"),
    [
        (None, None, False),
        (0, None, False),
        (7, None, False),
        (200, None, False),
        (None, 5, False),
        (None, None, True),
        (3, 100, True),
    ],
    ids=[
        "default",
        "explicit-zero",
        "explicit-7",
        "explicit-200",
        "priority-5",
        "end-of-group",
        "all-fields",
    ],
)
async def test_subgroup_header_variants_are_delivered(
    moq_pair: MOQTPair,
    subgroup_id: int | None,
    publisher_priority: int | None,
    end_of_group: bool,
) -> None:
    """
    subgroup ヘッダの各フィールドの組み合わせでオブジェクトが配送されることを確認する。

    Subgroup ID を明示する場合は SUBGROUP_ID_MODE を 0b10 にしなければならない
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。Publisher Priority を
    省略するかどうかと End of Group の有無も含めて、受信側が同じペイロードを
    得られることを検証する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    await published[0].send_object(
        1,
        0,
        b"header variant",
        subgroup_id=subgroup_id,
        publisher_priority=publisher_priority,
        end_of_group=end_of_group,
    )

    received = await _take_objects(subscription, 1)

    assert len(received) == 1
    assert received[0].payload == b"header variant"


async def test_subscribe_and_receive_objects_over_datagram(moq_pair: MOQTPair) -> None:
    """
    オブジェクトデータグラムの配送を確認する。

    subgroup ストリームではなくデータグラムで送ったオブジェクトが、
    同じ Group ID と Object ID で受信できることを検証する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    await published[0].send_datagram(7, 0, b"datagram payload")

    received = await _take_objects(subscription, 1)

    assert len(received) == 1
    assert received[0].group_id == 7
    assert received[0].object_id == 0
    assert received[0].payload == b"datagram payload"


async def test_datagram_with_an_empty_payload_is_delivered(moq_pair: MOQTPair) -> None:
    """
    ペイロードが空のオブジェクトデータグラムが配送されることを確認する。

    データグラムはペイロード長を持たないため、ペイロードが無い場合は STATUS bit を
    立てて Object Status を明示しなければならない
    (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    await published[0].send_datagram(7, 0, b"")

    received = await _take_objects(subscription, 1)

    assert len(received) == 1
    assert received[0].group_id == 7
    assert received[0].object_id == 0
    assert received[0].payload == b""
    assert received[0].status == moqt.OBJECT_STATUS_NORMAL


@pytest.mark.parametrize(
    "status",
    [
        moqt.OBJECT_STATUS_NORMAL,
        moqt.OBJECT_STATUS_END_OF_GROUP,
        moqt.OBJECT_STATUS_END_OF_TRACK,
    ],
    ids=["normal", "end-of-group", "end-of-track"],
)
@pytest.mark.parametrize("send", ["subgroup", "datagram"], ids=["subgroup", "datagram"])
async def test_object_status_is_delivered(
    moq_pair: MOQTPair,
    status: int,
    send: str,
) -> None:
    """
    Object Status を付けたオブジェクトが受信側で同じ status として観測されることを確認する。

    ペイロード長 0 のオブジェクトは Object Status を明示する
    (draft-ietf-moq-transport-23 §11.1.1 (Object Status))。subgroup とデータグラムの
    どちらの経路でも status が保たれることを検証する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    await _send_object(published[0], send, b"", status)

    received = await _take_objects_or_report(subscription, 1, moq_pair.client)

    assert len(received) == 1
    assert received[0].payload == b""
    assert received[0].status == status


@pytest.mark.parametrize("send", ["subgroup", "datagram"], ids=["subgroup", "datagram"])
async def test_object_status_rejects_a_payload(moq_pair: MOQTPair, send: str) -> None:
    """
    Normal 以外の Object Status にペイロードを付けた場合に拒否することを確認する。

    draft-ietf-moq-transport-23 §11.1.1 (Object Status): "An Object MUST have an
    empty payload unless its Object Status value is registered as permitting a
    payload in the Object Status registry"。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    with pytest.raises(MOQTError, match="requires an empty payload"):
        await _send_object(published[0], send, b"data", moqt.OBJECT_STATUS_END_OF_GROUP)


@pytest.mark.parametrize("send", ["subgroup", "datagram"], ids=["subgroup", "datagram"])
async def test_object_status_rejects_an_unknown_value(moq_pair: MOQTPair, send: str) -> None:
    """
    未知の Object Status を拒否することを確認する。

    draft-ietf-moq-transport-23 §11.1.1 (Object Status): "Any other value SHOULD be
    treated as a protocol error"。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    with pytest.raises(MOQTError, match="unknown object status"):
        await _send_object(published[0], send, b"", 0x99)


@pytest.mark.parametrize("oversized", [False, True], ids=["fits", "oversized"])
async def test_datagram_size_is_reported_before_sending(
    moq_pair: MOQTPair,
    caplog: pytest.LogCaptureFixture,
    *,
    oversized: bool,
) -> None:
    """
    経路に依存せず運べる大きさを超えるデータグラムを送信前に警告することを確認する。

    上限を超えたデータグラムは経路によっては通知なく破棄され、送信側からは検知
    できない (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。受信待ちで
    止まる前に原因が分かるよう、送信時に警告を記録する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # MOQT のヘッダもデータグラムに含まれるため、ペイロードは上限と同じか半分にする
    payload_size = moqt.MAX_DATAGRAM_SIZE if oversized else moqt.MAX_DATAGRAM_SIZE // 2

    with caplog.at_level(logging.WARNING, logger="moqt.moq._runtime"):
        await published[0].send_datagram(1, 0, bytes(payload_size))

    reported = "exceeds the portable limit" in caplog.text
    assert reported is oversized


async def test_server_keeps_serving_after_a_client_closes(
    moq_server: Server,
    moq_client_factory: ClientFactory,
) -> None:
    """
    client が接続を閉じたあとも server が新しい接続を受け付けることを確認する。

    接続の終了時には、トランスポートの後始末として制御ストリームや要求ストリームの
    終端が server へ届く。制御ストリームは session の生存中に閉じてはならないため
    (draft-ietf-moq-transport-23 §6.4.1 (Unidirectional Streams))、これらを状態機械が
    プロトコル違反として拒否しても server は動き続けなければならない。
    """
    first = await moq_client_factory()
    assert first.established

    await first.close()
    await wait_until(lambda: not first.established)

    # server が生きていれば SETUP が成立する。動いていなければ接続がタイムアウトする
    second = await moq_client_factory()
    assert second.established


async def test_fetch_receives_objects(moq_pair: MOQTPair) -> None:
    """
    FETCH で要求した過去のオブジェクトが fetch stream で届くことを確認する。

    client が FETCH を送り、server が FETCH_OK と fetch stream でオブジェクトを
    返す。Group ID / Object ID / ペイロードが送信側と一致することを検証する。

    fetch stream の Group ID と Object ID は直前のオブジェクトを基準に差分で
    表現されるため、同じ Group 内の 2 件目と Group をまたぐ 3 件目を含める
    (draft-ietf-moq-transport-23 §11.4.1.1 (Flags))。ペイロード長 0 の
    オブジェクトも扱う。
    """
    responded = False

    async def on_fetch(request: FetchRequest) -> None:
        nonlocal responded
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (6, 1)})
        await response.send_object(5, 10, b"fetched-1")
        await response.send_object(5, 11, b"fetched-2")
        await response.send_object(6, 0, b"fetched-3")
        await response.send_object(6, 1, b"")
        await response.close()
        responded = True

    moq_pair.server.on_fetch(on_fetch)

    fetch = await moq_pair.client.fetch(NAMESPACE, TRACK_NAME)
    assert fetch.end_of_track is False
    assert fetch.end_location == (6, 1)
    await wait_until(lambda: responded)

    received = await _take_fetch_objects(fetch, 4)
    assert [item.group_id for item in received] == [5, 5, 6, 6]
    assert [item.object_id for item in received] == [10, 11, 0, 1]
    assert [item.payload for item in received] == [
        b"fetched-1",
        b"fetched-2",
        b"fetched-3",
        b"",
    ]


async def test_fetch_responds_in_a_descending_group_order(moq_pair: MOQTPair) -> None:
    """
    GROUP_ORDER が Descending の FETCH で Group が降順に届くことを確認する。

    fetch ストリームの Group ID は差分で表現され、その解決方向は要求された
    GROUP_ORDER で決まる。要求と逆向きの Group は差分で表現できないため拒否する
    (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter) /
    §11.4.1.1 (Flags))。
    """
    responses: list[FetchResponse] = []

    async def on_fetch(request: FetchRequest) -> None:
        # 逆向きの Group 9 も応答範囲には入るよう、終端を (9, 1) にする。
        # 応答範囲の外の Group は Range Filter で破棄されるため、Group Order の
        # 向きの検査は範囲内の Group で行う
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (9, 1)})
        responses.append(response)
        # Descending の要求なので Group を降順に送る
        await response.send_object(8, 1, b"group-8")
        await response.send_object(7, 0, b"group-7")

    moq_pair.server.on_fetch(on_fetch)

    fetch = await moq_pair.client.fetch(
        NAMESPACE, TRACK_NAME, {moqt.PARAM_GROUP_ORDER: GROUP_ORDER_DESCENDING}
    )
    await wait_until(lambda: bool(responses))

    received = await _take_fetch_objects(fetch, 2)

    assert [(item.group_id, item.object_id) for item in received] == [(8, 1), (7, 0)]
    assert [item.payload for item in received] == [b"group-8", b"group-7"]

    # 要求と逆向きの Group は差分で表現できない
    with pytest.raises(MOQTError, match="descending group order"):
        await responses[0].send_object(9, 0, b"ascending")

    await responses[0].close()


async def test_fetch_response_reports_end_of_range(moq_pair: MOQTPair) -> None:
    """
    FETCH 応答の End of Range 3 種が peer の `Fetch.ranges()` で観測されることを確認する。

    End of Range は要求された範囲にオブジェクトが無い場合や不明な場合に送る。
    種類は Serialization Flags の特殊値で表し、Group ID と Object ID を絶対値で運ぶ
    (draft-ietf-moq-transport-23 §11.4.1 (Fetch Header) Table 8 /
    §11.4.2 (End of Range))。
    """

    async def on_fetch(request: FetchRequest) -> None:
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (7, 3)})
        await response.send_end_of_non_existent_range(3, 7)
        # End of Range の後は Group ID と Object ID の基準が End of Range の値になる
        await response.send_object(4, 0, b"after-end-of-range")
        await response.send_end_of_unknown_range(5, 1)
        await response.send_end_of_timed_out_range(6, 2)
        await response.send_end_of_gone_range(7, 3)
        await response.close()

    moq_pair.server.on_fetch(on_fetch)

    fetch = await moq_pair.client.fetch(NAMESPACE, TRACK_NAME)
    ranges = await _take_fetch_ranges(fetch, 4)
    objects = await _take_fetch_objects(fetch, 1)

    assert ranges == [
        ("end_of_non_existent_range", 3, 7),
        ("end_of_unknown_range", 5, 1),
        ("end_of_timed_out_range", 6, 2),
        ("end_of_gone_range", 7, 3),
    ]
    assert [(item.group_id, item.object_id, item.payload) for item in objects] == [
        (4, 0, b"after-end-of-range")
    ]


async def test_fetch_response_carries_properties_and_datagram_origin(
    moq_pair: MOQTPair,
) -> None:
    """
    properties 付きの fetch オブジェクトと datagram 起源のオブジェクトを送れることを確認する。

    Properties は Object Properties の生バイト列であり、フラグの bit 5 を立てて
    Publisher Priority の後ろに置く。datagram 起源のオブジェクトはフラグの bit 6 を
    立て、Subgroup ID を wire に載せない
    (draft-ietf-moq-transport-23 §11.4.1.1 (Flags) / §11.1.2 (Object Properties))。
    """
    properties = moqt.ObjectProperties()
    properties.add(moqt.PROP_PRIOR_GROUP_ID_GAP, 2)

    async def on_fetch(request: FetchRequest) -> None:
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (9, 1)})
        # PRIOR_GROUP_ID_GAP は現在の Group ID を超えられないため、Group 9 から始める
        await response.send_object(9, 0, b"with-properties", properties_data=properties.encode())
        # 同じ Group / Subgroup で Publisher Priority を変える。datagram 起源の
        # オブジェクトは Subgroup 単位の Priority 一貫性検査の対象外であり、
        # bit 6 が立っていなければ受信側がプロトコル違反として拒否する
        # (draft-ietf-moq-transport-23 §11.4.1.1 (Flags))
        await response.send_object(
            9, 1, b"datagram-origin", publisher_priority=200, datagram_origin=True
        )
        await response.close()

    moq_pair.server.on_fetch(on_fetch)

    fetch = await moq_pair.client.fetch(NAMESPACE, TRACK_NAME)
    received = await _take_fetch_objects(fetch, 2)

    assert [item.payload for item in received] == [b"with-properties", b"datagram-origin"]
    assert [(item.group_id, item.object_id) for item in received] == [(9, 0), (9, 1)]
    # datagram 起源のオブジェクトは Subgroup ID を運ばないため 0 として解決される
    assert [item.subgroup_id for item in received] == [0, 0]
    assert [item.publisher_priority for item in received] == [128, 200]

    # 送信側が指定した Properties は受信側の `MOQTObject.properties` から参照できる。
    # 表現は subgroup 経路と同じ `Properties Length (varint) | Properties データ` である
    # (draft-ietf-moq-transport-23 §11.4.1.1 (Flags))
    properties_bytes = received[0].properties
    assert properties_bytes is not None
    assert properties_bytes == properties.encode()
    assert moqt.ObjectProperties.decode(properties_bytes)[0].prior_group_id_gap == 2
    # Properties を指定せずに送ったオブジェクトは `None` になる
    assert received[1].properties is None


async def test_fetch_iterator_ends_when_the_fetch_stream_closes(moq_pair: MOQTPair) -> None:
    """
    fetch データストリームの終端で `Fetch.objects()` の反復が終わることを確認する。

    subscriber は FETCH データストリームの FIN で fetch の状態を Terminated にする。
    このとき状態機械はイベントを発行しないため、I/O 層が終端を観測して反復を
    終わらせる (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
    """

    async def on_fetch(request: FetchRequest) -> None:
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (1, 0)})
        await response.send_object(1, 0, b"fetched")
        await response.close()

    moq_pair.server.on_fetch(on_fetch)

    fetch = await moq_pair.client.fetch(NAMESPACE, TRACK_NAME)

    async def collect_all() -> list[MOQTObject]:
        return [item async for item in fetch.objects()]

    items = await asyncio.wait_for(collect_all(), timeout=OBJECT_TIMEOUT)

    assert [(item.group_id, item.object_id, item.payload) for item in items] == [(1, 0, b"fetched")]


async def test_fetch_cleanup_waits_for_the_request_stream_to_close(
    moq_pair: MOQTPair,
) -> None:
    """
    fetch データストリームの終端で fetch が終端しても、bidi request stream が
    閉じるまでは状態機械の fetch を回収しないことを確認する。

    subscriber 側の fetch は bidi request stream の終端を確認する前に
    `forget_fetch` すると、後から届く request stream の終端が unknown request id の
    プロトコル違反になる。fetch データストリームを先に閉じ、クライアントが
    fetch の反復を終えたあとに bidi request stream を閉じても、セッションが
    維持されることを確認する
    (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management) /
    §6.4.2.2 (Graceful Request Stream Closure))。
    """
    request_stream_id: int | None = None
    request_stream_closed = asyncio.Event()

    async def on_server_event(_runtime: Runtime, event: NativeEvent) -> None:
        # peer から届いた FETCH の request stream ID を記録する
        nonlocal request_stream_id
        if event.kind == "fetch" and event.stream_id is not None:
            request_stream_id = event.stream_id

    async def on_fetch(request: FetchRequest) -> None:
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (1, 0)})
        await response.send_object(1, 0, b"fetched")
        # fetch データストリームだけを先に閉じる
        await response.close()
        # クライアントが fetch を回収し終えてから bidi request stream を閉じる
        await request_stream_closed.wait()
        assert request_stream_id is not None
        await moq_pair.session.runtime.send_stream_data(request_stream_id, b"", True)

    moq_pair.server.on_event(on_server_event)
    moq_pair.server.on_fetch(on_fetch)

    # クライアントが観測したイベントを記録する
    client_events: list[NativeEvent] = []

    async def on_client_event(event: NativeEvent) -> None:
        client_events.append(event)

    moq_pair.client.on_event(on_client_event)

    fetch = await moq_pair.client.fetch(NAMESPACE, TRACK_NAME)
    received = await _take_fetch_objects(fetch, 1)
    assert received[0].payload == b"fetched"
    # fetch データストリームの終端で反復が終わるまで待つ。ここでクライアントは
    # fetch のクリーンアップを実行済みである
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(fetch.objects()), OBJECT_TIMEOUT)

    # bidi request stream の終端をクライアントへ届ける
    request_stream_closed.set()
    await wait_until(
        lambda: (
            not moq_pair.client.established
            or any(event.kind == "request_terminated" for event in client_events)
        )
    )
    assert moq_pair.client.established is True
    # request stream の終端を処理したあとに fetch が回収される
    await wait_until(lambda: moq_pair.client.fetch_state(fetch.request_id) is None)


def test_low_level_names_are_exported_from_the_package_root() -> None:
    """
    `moqt` の `__all__` に挙げた名前がすべて取り出せることを確認する。

    利用者が `moqt.moqt` や `moqt.loc` ではなく `moqt` から import できることを
    検証する。
    """
    package = importlib.import_module("moqt")
    for name in package.__all__:
        assert getattr(package, name, None) is not None, name


def test_high_level_names_are_exported_from_moqt_moq() -> None:
    """
    `moqt.moq` の `__all__` に挙げた名前がすべて取り出せることを確認する。

    利用者が `moqt.moq.client` ではなく `moqt.moq` から import できることを
    検証する。
    """
    package = importlib.import_module("moqt.moq")
    for name in package.__all__:
        assert getattr(package, name, None) is not None, name


def test_legacy_moq_package_is_not_installed() -> None:
    """
    改名前の `moq` パッケージが残っていないことを確認する。

    互換シムを置かない方針であるため、`moq` が import できる状態は改名の
    取りこぼしである。
    """
    assert importlib.util.find_spec("moq") is None


async def test_reset_subgroup_allows_a_new_subgroup_on_the_same_track(
    moq_pair: MOQTPair,
) -> None:
    """
    subgroup を reset した後も同じ Track で配信を続けられることを確認する。

    reset は送信済みのデータを破棄し
    (draft-ietf-moq-transport-23 §12.5 (Stream Reset Error Codes))、次のオブジェクトは
    新しい subgroup ストリームで送る。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # オブジェクトを送ってから同じ subgroup を reset する
    publication = published[0]
    await publication.send_object(1, 0, b"discarded")
    await publication.reset_subgroup(moqt.STREAM_CANCELLED)

    # reset の後は同じ Request ID で新しい subgroup を開ける
    await publication.send_object(2, 0, b"kept")

    received = await _take_objects_in_group(subscription, 2)

    assert [item.payload for item in received if item.group_id == 2] == [b"kept"]


async def test_reset_subgroup_at_keeps_the_connection_usable(moq_pair: MOQTPair) -> None:
    """
    RESET_STREAM_AT で subgroup を reset してもセッションが壊れないことを確認する。

    先頭 `reliable_size` バイトは peer へ届き、残りは破棄される
    (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams))。
    どのバイトまで届くかはトランスポートの実装に依存するため、ここでは API が
    受理され、その後の配信が続くことだけを確認する。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    publication = published[0]
    await publication.send_object(1, 0, b"partial")
    # stream type の 1 バイトと subgroup ヘッダの 3 バイトだけを確実に届ける
    await publication.reset_subgroup_at(4, moqt.STREAM_CANCELLED)
    await publication.send_object(2, 0, b"kept")

    received = await _take_objects_in_group(subscription, 2)

    assert [item.payload for item in received if item.group_id == 2] == [b"kept"]


async def test_fill_parameters_open_a_fill_fetch_stream(moq_pair: MOQTPair) -> None:
    """
    FILL_PARAMETERS 付きの購読で fill fetch stream が開かれることを確認する。

    peer が過去のオブジェクトの補充を求めた場合、publisher は fill fetch stream を
    開いて応答する (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。開く契機の
    イベントには、起因した subscription の Request ID と解決済みの fill range が載る。
    """
    opened: list[tuple[int, int]] = []
    fills: list[dict[str, object]] = []

    published: list[Publication] = []

    async def on_fill_fetch_stream(runtime: Runtime, request_id: int, stream_id: int) -> None:
        opened.append((request_id, stream_id))

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    async def on_event(runtime: Runtime, event: NativeEvent) -> None:
        if event.kind == "open_fill_fetch_stream":
            fills.append(dict(event.message or {}))

    moq_pair.server.on_fill_fetch_stream(on_fill_fetch_stream)
    moq_pair.server.on_subscribe(on_subscribe)
    moq_pair.server.on_event(on_event)

    # fill の範囲は Largest Object を超えられないため、先に 1 件配信して観測させる
    await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))
    await published[0].send_object(1, 0, b"original")

    # 補充を求める購読を送る。FILL_PARAMETERS の内側は補充の範囲を指定する
    fill_subscription = await moq_pair.client.subscribe(
        NAMESPACE,
        TRACK_NAME,
        {moqt.PARAM_FILL_PARAMETERS: {moqt.PARAM_FILL_TIMEOUT: 1000}},
    )

    await wait_until(lambda: bool(opened))
    assert opened[0][0] >= 0
    assert opened[0][1] >= 0

    # SUBSCRIBE 起因の fill は、起因した subscription と同じ Request ID を使う
    assert opened[0][0] == fill_subscription.request_id

    # fill range は開設時点の Largest Object まで解決済みであり、範囲の始点と終点が読める
    await wait_until(lambda: bool(fills))
    assert fills[0]["subscription_request_id"] == fill_subscription.request_id
    assert fills[0]["start"] == (0, 0)
    assert fills[0]["end"] == (1, 0)
    # 購読にも FILL_PARAMETERS の内側にも GROUP_ORDER が無いため既定値の Ascending になり、
    # 購読にも FILL_PARAMETERS の内側にも Range Filters が無いため false になる
    assert fills[0]["group_order"] == GROUP_ORDER_ASCENDING
    assert fills[0]["has_range_filters"] is False


async def test_fill_event_reports_effective_group_order_and_range_filters(
    moq_certificates: tuple[str, str],
) -> None:
    """
    fill fetch stream のイベントが、購読から解決した実効値を持つことを確認する。

    GROUP_ORDER は FILL_PARAMETERS の内側、購読、Track Properties の既定値、Ascending の
    順で解決する。Range Filters は購読のものを継承し、FILL_PARAMETERS の内側で型ごとに
    上書き・削除される。イベントの `group_order` と `has_range_filters` はこの実効値を
    表す (draft-ietf-moq-transport-23 §3.4 (Fill Semantics) /
    §9.19.15 (FILL PARAMETERS Parameter))。
    """
    certfile, keyfile = moq_certificates
    # Range Filter を購読に載せるには publisher が MAX_FILTER_RANGES を宣言する必要がある
    # (draft-ietf-moq-transport-23 §3.3.2 (Range Filters))。
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        setup_options={moqt.SETUP_OPTION_MAX_FILTER_RANGES: 8},
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        fills: list[dict[str, object]] = []
        published: list[Publication] = []

        async def on_subscribe(request: SubscriptionRequest) -> None:
            published.append(await request.subscribe_ok(TRACK_ALIAS))

        async def on_event(runtime: Runtime, event: NativeEvent) -> None:
            if event.kind == "open_fill_fetch_stream":
                fills.append(dict(event.message or {}))

        server.on_subscribe(on_subscribe)
        server.on_event(on_event)
        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            verify_peer=False,
        )
        await client.connect()

        # fill の範囲を Largest Object まで確定させるため、先に 1 件配信する
        await client.subscribe(NAMESPACE, TRACK_NAME)
        await wait_until(lambda: bool(published))
        await published[0].send_object(1, 0, b"original")

        # 購読に OBJECTID_FILTER を載せ、FILL_PARAMETERS の内側で GROUP_ORDER だけを
        # Descending に上書きする。Range Filter は内側で削除されないため継承される
        await client.subscribe(
            NAMESPACE,
            TRACK_NAME,
            {
                moqt.PARAM_OBJECTID_FILTER: _range_filter(0, 0, 1),
                moqt.PARAM_FILL_PARAMETERS: {
                    moqt.PARAM_FILL_TIMEOUT: 1000,
                    moqt.PARAM_GROUP_ORDER: GROUP_ORDER_DESCENDING,
                },
            },
        )

        await wait_until(lambda: bool(fills))
        assert fills[0]["group_order"] == GROUP_ORDER_DESCENDING
        assert fills[0]["has_range_filters"] is True
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_publish_state_notify_is_delivered_to_the_subscriber(moq_pair: MOQTPair) -> None:
    """
    PUBLISH_STATE_NOTIFY が購読側のコールバックへ届くことを確認する。

    通知は publisher が自分の request で送り、subscriber が応答せずに受理する。
    購読のクレジットも消費しない (draft-ietf-moq-transport-23 §9.10
    (PUBLISH_STATE_NOTIFY))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    received: list[dict[int, object]] = []

    async def on_publish_state_notify(parameters: dict[int, object]) -> None:
        received.append(parameters)

    moq_pair.client.on_publish_state_notify(on_publish_state_notify)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 状態として LARGEST_OBJECT を通知する
    await published[0].send_publish_state_notify({moqt.PARAM_LARGEST_OBJECT: (2, 5)})

    await wait_until(lambda: bool(received))
    # パラメータは型付きで読める
    assert moqt.MessageParameters(received[0]).largest_object == (2, 5)

    # 通知は購読を終わらせない。続けて送ったオブジェクトが届く
    await published[0].send_object(1, 0, b"after-notify")

    objects = await _take_objects(subscription, 1)

    assert objects[0].payload == b"after-notify"


async def test_client_goaway_is_notified_to_the_server(moq_pair: MOQTPair) -> None:
    """
    client の GOAWAY が server へ届くことを確認する。

    受信した GOAWAY は、その session と移行先の情報としてアプリへ通知される。
    GOAWAY の受信後、状態機械はその peer への新規 request の送信を拒否する
    (draft-ietf-moq-transport-23 §9.2 (GOAWAY))。
    """
    received: list[tuple[ServerSession, PeerGoaway]] = []

    async def on_goaway(session: ServerSession, info: PeerGoaway) -> None:
        received.append((session, info))

    moq_pair.server.on_goaway(on_goaway)

    # client は移行先を通知できないため new session URI は空になる
    await moq_pair.client.goaway(timeout=0)

    await wait_until(lambda: bool(received))
    assert received[0][0].session_id == moq_pair.session.session_id
    assert received[0][1].new_session_uri == b""
    assert received[0][1].timeout == 0


async def test_datagram_priority_mismatch_cancels_the_subscription(moq_pair: MOQTPair) -> None:
    """
    同じ Location の重複 Object の Priority が食い違うと購読が取り消されることを確認する。

    draft-ietf-moq-transport-23 §12.1 (Malformed Tracks): "When a subscriber detects a
    Malformed Track, it MUST cancel any corresponding subscription or fetches for that
    Track from that publisher, and SHOULD deliver an error to the application."
    セッションは閉じず、取り消された購読のオブジェクトが届かなくなる。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 同じ Group ID と Object ID のデータグラムを、違う Priority で 2 回送る
    await published[0].send_datagram(1, 0, b"first", publisher_priority=10)
    received = await _take_objects(subscription, 1)
    assert received[0].payload == b"first"

    await published[0].send_datagram(1, 0, b"second", publisher_priority=20)

    # 重複 Object の不一致を検出した購読は取り消され、オブジェクトの到着が終わる
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(subscription.objects()), timeout=OBJECT_TIMEOUT)

    # §12.1 が求めるのは購読の取り消しであり、セッションの終了ではない
    assert moq_pair.client.established is True


async def test_datagram_priority_mismatch_cancels_all_subscriptions_for_the_track(
    moq_pair: MOQTPair,
) -> None:
    """
    同じ Track の他の購読も Malformed Track で取り消されることを確認する。

    draft-ietf-moq-transport-23 §12.1 (Malformed Tracks): "When a subscriber detects a
    Malformed Track, it MUST cancel any corresponding subscription or fetches for that
    Track from that publisher." 取り消す対象は malformed を検出した購読だけでなく、
    同じ Track の全購読である。セッションは閉じない。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        # 同じ Track への購読でも Track Alias は購読ごとに変える
        published.append(await request.subscribe_ok(len(published) + 1))

    moq_pair.server.on_subscribe(on_subscribe)

    first = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    second = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: len(published) == 2)

    # 1 つ目の購読へ、同じ Location の Priority が食い違う Object を 2 回送る
    await published[0].send_datagram(1, 0, b"first", publisher_priority=10)
    received = await _take_objects(first, 1)
    assert received[0].payload == b"first"

    await published[0].send_datagram(1, 0, b"second", publisher_priority=20)

    # malformed を検出した購読だけでなく、同じ Track の 2 つ目の購読も取り消される
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(first.objects()), timeout=OBJECT_TIMEOUT)
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(second.objects()), timeout=OBJECT_TIMEOUT)

    # §12.1 が求めるのは購読の取り消しであり、セッションの終了ではない
    assert moq_pair.client.established is True


async def test_datagram_end_of_group_ends_the_group(moq_pair: MOQTPair) -> None:
    """
    END_OF_GROUP を宣言したデータグラムで Group の終端が伝わることを確認する。

    END_OF_GROUP bit は「同じ Group ID で、この Object ID より大きい Object ID の Object は
    存在しない」ことを宣言する (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    受信側は宣言位置を Group の終端として記録し、それより後ろの Object を Malformed Track
    として扱う (§12.1 (Malformed Tracks))。セッションは閉じず、購読が取り消される。

    同じデータグラムに STATUS と END_OF_GROUP を同時に指定すると無効な Type 値になり、
    送信前に拒否される (§11.2.1)。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # STATUS と END_OF_GROUP の同時指定は送信前に拒否される
    with pytest.raises(MOQTError, match="STATUS and END_OF_GROUP cannot both be set"):
        await published[0].send_datagram(
            3,
            0,
            b"",
            status=moqt.OBJECT_STATUS_END_OF_GROUP,
            end_of_group=True,
        )

    # Group 3 の Object ID 0 が Group の最後であることを宣言する
    await published[0].send_datagram(3, 0, b"last in group", end_of_group=True)
    received = await _take_objects(subscription, 1)
    assert (received[0].group_id, received[0].object_id) == (3, 0)
    assert received[0].payload == b"last in group"

    # 宣言位置より大きい Object ID を送ると、購読側で Malformed Track として検出される
    await published[0].send_datagram(3, 1, b"after the end")

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(subscription.objects()), timeout=OBJECT_TIMEOUT)

    # §12.1 が求めるのは購読の取り消しであり、セッションの終了ではない
    assert moq_pair.client.established is True


async def test_subscribe_ok_metadata_is_exposed(moq_pair: MOQTPair) -> None:
    """
    SUBSCRIBE_OK が運んだパラメータと Track Properties を購読から参照できることを確認する。

    EXPIRES と LARGEST_OBJECT は publisher が購読条件を確定するために返す値であり、
    subscriber がこれを読めないと購読の有効期限や配信済みの範囲を判断できない
    (draft-ietf-moq-transport-23 §9.19 (Control Message Parameters) /
    §8.4 (Track and Object Properties))。
    """
    # LARGEST_OBJECT と Track Properties を付けた SUBSCRIBE_OK を返す
    largest_object = (7, 9)
    track_properties: dict[int, object] = {moqt.PROP_DEFAULT_PUBLISHER_PRIORITY: 200}

    async def on_subscribe(request: SubscriptionRequest) -> None:
        await request.subscribe_ok(
            TRACK_ALIAS,
            parameters={moqt.PARAM_LARGEST_OBJECT: largest_object},
            track_properties=track_properties,
        )

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)

    # LARGEST_OBJECT は (Group ID, Object ID) を表すエンコード済みバイト列として届く。
    # LARGEST_OBJECT の Value は Group ID と Object ID の 2 つの vi64 である
    # (draft-ietf-moq-transport-23 §9.19.17 (LARGEST OBJECT Parameter))。
    assert moqt.PARAM_LARGEST_OBJECT in subscription.parameters
    encoded = subscription.parameters[moqt.PARAM_LARGEST_OBJECT]
    assert isinstance(encoded, bytes)
    group_id, consumed = moqt.decode_varint(encoded)
    object_id = moqt.decode_varint(encoded[consumed:])[0]
    assert (group_id, object_id) == largest_object

    # Track Properties は型番号をキーにした辞書として届く
    assert subscription.track_properties == track_properties


async def test_request_ok_metadata_is_exposed(moq_pair: MOQTPair) -> None:
    """
    REQUEST_OK が運んだパラメータを配信から参照できることを確認する。

    PUBLISH への応答は REQUEST_OK であり、publisher が返す EXPIRES は配信の有効期限を
    表す。配信側がこれを読めないと、いつ配信を終えるかを判断できない
    (draft-ietf-moq-transport-23 §9.3 (REQUEST_OK) /
    §9.19 (Control Message Parameters))。
    """
    # REQUEST_OK に EXPIRES を載せて受け入れる。REQUEST_OK が Track Properties を
    # 運べるのは TRACK_STATUS への応答だけで、PUBLISH への応答では空でなければならない
    # (draft-ietf-moq-transport-23 §9.3 (REQUEST_OK))
    expires_ms = 30_000

    async def on_publish(request: PublisherRequest) -> None:
        await request.accept(parameters={moqt.PARAM_EXPIRES: expires_ms})

    moq_pair.server.on_publish(on_publish)

    publication = await moq_pair.client.publish(NAMESPACE, TRACK_NAME, TRACK_ALIAS)

    # EXPIRES はミリ秒単位の vi64 として届く
    # (draft-ietf-moq-transport-23 §9.19.16 (EXPIRES Parameter))
    assert moqt.PARAM_EXPIRES in publication.parameters
    encoded = publication.parameters[moqt.PARAM_EXPIRES]
    assert isinstance(encoded, bytes)
    assert moqt.decode_varint(encoded) == (expires_ms, len(encoded))

    # Track Properties を運ばない応答では空の辞書になる
    assert publication.track_properties == {}


async def test_client_verifies_server_with_ca_file(
    moq_client_factory: ClientFactory,
    moq_certificates: tuple[str, str],
) -> None:
    """`ca_file` に指定した証明書でサーバーを検証できることを確認する。"""
    certfile, _ = moq_certificates
    client = await moq_client_factory(verify_peer=True, ca_file=certfile)
    assert client.established is True


async def test_terminated_subscription_is_removed_from_the_session(moq_pair: MOQTPair) -> None:
    """
    終了した購読が状態機械から回収されることを確認する。

    状態機械は request ごとに購読状態と送受信ストリームの簿記を保持するため、終了した
    購読を回収しないと長時間動くセッションでメモリ使用量が増え続ける。回収できるのは
    Terminated になり、drain が満了し、open 中の受信 stream が無くなった時点である
    (draft-ietf-moq-transport-23 §3.1.2 (Subscription State Management))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # 確立中の購読は状態機械に残っている
    assert subscription.request_id in moq_pair.client.subscriptions()

    # 購読を終了すると状態機械から回収される
    await subscription.close()
    await wait_until(lambda: subscription.request_id not in moq_pair.client.subscriptions())

    # 回収後も Request ID の照会は安全であり、セッションは壊れていない
    assert moq_pair.client.subscription_state(subscription.request_id) is None
    assert moq_pair.client.established is True


async def test_cancelled_fetch_is_removed_from_the_session(
    moq_pair: MOQTPair,
    moq_client_factory: ClientFactory,
) -> None:
    """
    取り消した fetch が状態機械から回収されることを確認する。

    fetch は cancel すると fetch stream が reset され、Request ID の照会からも
    消える。回収しないと fetch の簿記がセッション内に残り続ける
    (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
    """
    responded = False

    async def on_fetch(request: FetchRequest) -> None:
        nonlocal responded
        response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (1, 0)})
        await response.send_object(1, 0, b"fetched")
        await response.send_end_of_track()
        responded = True

    moq_pair.server.on_fetch(on_fetch)

    fetch = await moq_pair.client.fetch(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: responded)

    received = await _take_fetch_objects(fetch, 1)
    assert received[0].payload == b"fetched"

    # cancel すると fetch の状態機械のエントリが回収される
    await fetch.cancel()
    await wait_until(lambda: fetch.request_id not in moq_pair.client.fetches())

    assert moq_pair.client.fetch_state(fetch.request_id) is None
    assert moq_pair.client.established is True


async def test_subgroup_id_mode_first_object_id_is_delivered(moq_pair: MOQTPair) -> None:
    """
    Subgroup ID を最初の Object ID として決めるモードで配送できることを確認する。

    このモードのヘッダは Subgroup ID フィールドを持たないため、受信側は最初の
    オブジェクトを受信した時点で Subgroup ID を確定する。2 件目以降のオブジェクトでも
    同じ Subgroup ID が載る
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # Subgroup ID を最初の Object ID として決めるモードで 2 件送る
    await published[0].send_object(
        1,
        5,
        b"first",
        subgroup_id_mode=SUBGROUP_ID_MODE_FIRST_OBJECT_ID,
    )
    await published[0].send_object(
        1,
        6,
        b"second",
        subgroup_id_mode=SUBGROUP_ID_MODE_FIRST_OBJECT_ID,
    )

    received = await _take_objects(subscription, 2)

    assert [item.object_id for item in received] == [5, 6]
    assert [item.payload for item in received] == [b"first", b"second"]
    # 最初の Object ID が Subgroup ID として確定する
    assert [item.subgroup_id for item in received] == [5, 5]


async def test_subgroup_id_mode_cannot_change_within_a_group(moq_pair: MOQTPair) -> None:
    """
    同じ Group の途中で Subgroup ID のモードを変えられないことを確認する。

    SUBGROUP_ID_MODE はヘッダで固定されるため、同じ subgroup の途中で違うモードを
    指定すると送信側が `MOQTError` で拒否する
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    await published[0].send_object(
        1,
        5,
        b"first",
        subgroup_id_mode=SUBGROUP_ID_MODE_FIRST_OBJECT_ID,
    )

    # 同じ Group でモードを変える送信は拒否される
    with pytest.raises(MOQTError, match="cannot change its subgroup id mode"):
        await published[0].send_object(1, 6, b"second", subgroup_id=3)

    # 最初のオブジェクトは届いており、セッションは壊れていない
    received = await _take_objects(subscription, 1)
    assert received[0].payload == b"first"
    assert received[0].subgroup_id == 5
    assert moq_pair.client.established is True


async def test_subgroup_id_modes_are_resolved_on_the_sending_side(moq_pair: MOQTPair) -> None:
    """
    送信側が Subgroup ID のモードと値の組み合わせを検証することを確認する。

    モードを省略した場合は `subgroup_id` を渡せば明示モード、渡さなければ 0 固定モードに
    なる。モードと値が食い違う送信は wire と状態機械が食い違うため、送信前に拒否する
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(TRACK_ALIAS))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe(NAMESPACE, TRACK_NAME)
    await wait_until(lambda: bool(published))

    # モードを省略した場合は 0 固定モードになる
    await published[0].send_object(1, 0, b"zero")
    received = await _take_objects(subscription, 1)
    assert received[0].subgroup_id == 0

    # モードと値が食い違う送信は拒否される
    with pytest.raises(MOQTError, match="subgroup id must be omitted"):
        await published[0].send_object(
            2,
            0,
            b"invalid",
            subgroup_id=3,
            subgroup_id_mode=SUBGROUP_ID_MODE_ZERO,
        )
    with pytest.raises(MOQTError, match="unknown subgroup id mode"):
        await published[0].send_object(2, 0, b"invalid", subgroup_id_mode="reserved")

    # 明示モードではヘッダの値がそのまま受信側へ届く
    await published[0].send_object(
        2,
        7,
        b"explicit",
        subgroup_id=3,
        subgroup_id_mode=SUBGROUP_ID_MODE_EXPLICIT,
    )
    received = await _take_objects(subscription, 1)
    assert received[0].payload == b"explicit"
    assert received[0].subgroup_id == 3


async def test_state_machine_session_close_reaches_the_peer(
    moq_pair: MOQTPair, moq_transport: Transport
) -> None:
    """
    状態機械が閉じたセッションが peer でも終了として観測できることを確認する。

    プロトコル違反で状態機械がセッションを閉じても WebTransport session が開いたままだと、
    peer は失敗に気づかず期限まで待ち続ける。MOQT の終了コードと理由をそのまま
    WebTransport session の終了として伝える
    (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    """
    closed: list[tuple[int, str]] = []

    async def on_event(runtime: Runtime, event: NativeEvent) -> None:
        if event.kind == "close":
            closed.append((int(event.code or 0), str(event.reason or "")))

    moq_pair.server.on_event(on_event)

    # クライアントが解釈できない stream type を送り、サーバーの状態機械を
    # プロトコル違反で終了させる
    stream_id = await moq_pair.client.open_stream()
    await moq_pair.client.send_stream_data(stream_id, b"\x00" + bytes(8), fin=True)

    # サーバー側の状態機械は不正な stream type と理由を伴って終了する
    # (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    await wait_until(lambda: bool(closed))
    assert closed[0][0] == moqt.SESSION_INVALID_STREAM_HEADER
    assert closed[0][1]

    # peer は MOQT セッションの終了として観測する
    await wait_until(lambda: not moq_pair.client.established)

    # peer のトランスポートは終了コードと理由を保持している。受信ループは終端で
    # これを送出するため、close() でも観測できる。接続方式によらず、状態機械が
    # 通知した終了コードと理由がそのまま届く
    with pytest.raises(TransportClosedError) as info:
        await moq_pair.client.close()
    assert info.value.error_code == moqt.SESSION_INVALID_STREAM_HEADER
    assert info.value.reason == closed[0][1]


def test_quic_server_rejects_allowed_origins(moq_certificates: tuple[str, str]) -> None:
    """
    QUIC 直接接続では Origin 検査を使えないため、指定を拒否することを確認する。

    Origin は WebTransport の CONNECT 要求で運ばれる値であり、QUIC 直接接続には
    対応する仕組みが無い。
    """
    certfile, keyfile = moq_certificates
    with pytest.raises(ValueError, match="allowed_origins is not supported for QUIC"):
        Server(
            host="127.0.0.1",
            port=0,
            certfile=certfile,
            keyfile=keyfile,
            transport=Transport.Quic,
            allowed_origins=["https://example.com"],
        )


def test_wt_h3_server_rejects_allowed_origins(moq_certificates: tuple[str, str]) -> None:
    """
    WT-H3 では Origin 検査を使えないため、指定を拒否することを確認する。

    Rust の WebTransport over HTTP/3 サーバーは CONNECT 要求の Origin ヘッダーを
    アプリケーションへ公開しない。検査しないまま受け入れると、指定した許可元以外の
    接続を黙って通してしまうため、指定自体を拒否する。
    """
    certfile, keyfile = moq_certificates
    with pytest.raises(ValueError, match="allowed_origins is not supported for WebTransport"):
        Server(
            host="127.0.0.1",
            port=0,
            certfile=certfile,
            keyfile=keyfile,
            transport=Transport.WebTransportOverHTTP3,
            allowed_origins=["https://example.com"],
        )


async def test_wt_h2_server_rejects_a_disallowed_origin(
    moq_certificates: tuple[str, str],
) -> None:
    """
    WT-H2 の server が許可していない Origin の接続を拒否することを確認する。

    Origin は WebTransport の CONNECT 要求で運ばれ、server は許可元と照合する
    (draft-ietf-webtrans-http2-16 Section 3.2)。拒否は HTTP/2 の 403 応答で伝わる。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        transport=Transport.WebTransportOverHTTP2,
        allowed_origins=["https://allowed.example"],
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client = Client(
        url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
        transport=Transport.WebTransportOverHTTP2,
        origin="https://denied.example",
        verify_peer=False,
    )
    try:
        with pytest.raises(ConnectionError):
            await client.connect(timeout=5.0)
    finally:
        await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_qmux_delivers_objects_to_the_subscriber(
    moq_certificates: tuple[str, str],
) -> None:
    """
    QMux 上の MOQT で SETUP と購読とオブジェクトの配送が動くことを確認する。

    QMux は TCP/TLS 上で QUIC v1 相当のストリーム多重化を提供し、MOQT のストリームは
    そのまま対応する。オブジェクトは単方向ストリームで運ばれる
    (draft-nandakumar-moq-qmux-moqt-00 §4.1 (Stream Mapping) / §4.3 (Object Delivery))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        transport=Transport.Qmux,
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        sessions: list[ServerSession] = []
        established = asyncio.Event()
        published: list[Publication] = []

        async def on_session_established(session: ServerSession) -> None:
            sessions.append(session)
            established.set()

        async def on_subscribe(request: SubscriptionRequest) -> None:
            published.append(await request.subscribe_ok(TRACK_ALIAS))

        server.on_session_established(on_session_established)
        server.on_subscribe(on_subscribe)

        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            transport=Transport.Qmux,
            verify_peer=False,
        )
        await client.connect()
        assert client.established

        await wait_until(lambda: established.is_set())
        subscription = await client.subscribe(NAMESPACE, TRACK_NAME)
        await wait_until(lambda: bool(published))
        await published[0].send_object(7, 3, b"qmux-object")

        received = await subscription.objects().__anext__()
        assert (received.group_id, received.object_id, received.payload) == (7, 3, b"qmux-object")
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_qmux_fetches_objects(moq_certificates: tuple[str, str]) -> None:
    """
    QMux 上で FETCH と fetch stream の配送が動くことを確認する。

    fetch stream も QMux のストリームへそのまま対応する
    (draft-nandakumar-moq-qmux-moqt-00 §4.1 (Stream Mapping))。
    """
    certfile, keyfile = moq_certificates
    server = Server(
        host="127.0.0.1",
        port=0,
        certfile=certfile,
        keyfile=keyfile,
        transport=Transport.Qmux,
    )
    await server.start()
    run_task = asyncio.create_task(server.run())
    client: Client | None = None
    try:
        responded = False

        async def on_fetch(request: FetchRequest) -> None:
            nonlocal responded
            response = await request.respond(parameters={moqt.PARAM_LARGEST_OBJECT: (5, 10)})
            await response.send_object(5, 10, b"fetched-over-qmux")
            await response.close()
            responded = True

        server.on_fetch(on_fetch)

        client = Client(
            url=f"moqt://127.0.0.1:{server.actual_port}/webtransport",
            transport=Transport.Qmux,
            verify_peer=False,
        )
        await client.connect()

        fetch = await client.fetch(NAMESPACE, TRACK_NAME)
        await wait_until(lambda: responded)
        received = await _take_fetch_objects(fetch, 1)
        assert [(item.group_id, item.object_id, item.payload) for item in received] == [
            (5, 10, b"fetched-over-qmux")
        ]
    finally:
        if client is not None:
            await client.close()
        await server.stop()
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task
