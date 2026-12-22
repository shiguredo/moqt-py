# 使い方

moqt-py の使い方をモジュールごとに示す。API の一覧、引数、定数、注意点は
[skills/moqt-py/SKILL.md](../skills/moqt-py/SKILL.md) にまとめている。

低レベル API はバイト列を入出力するだけで、ソケットにもイベントループにも依存しない。

## moqt.moqt

MOQT の codec と sans I/O セッション状態機械。ストリームの実体には触れず、呼び出し側が
peer とのバイト列の受け渡しを行う。

```python
from moqt.moqt import Session, decode_message, decode_varint

# 自側の制御ストリームの先頭バイト列を作る
session = Session.client("my-implementation")
data = session.start()
# 先頭の varint は SETUP メッセージの Type (0x2F00) であり、ストリーム種別を兼ねる
print(decode_varint(data))

# 制御メッセージを 1 件デコードする
message, consumed = decode_message(data)
print(message.kind, hex(message.type_id), message.body)
```

peer から受け取ったバイト列は `Session.receive_control` / `receive_request_stream` /
`receive_data_stream` / `receive_datagram` へ渡し、戻り値の `Event` に従って
`Session.send_*` が返すバイト列を送出する。SETUP の交換は次のように書ける。

```python
from moqt.moqt import Session

client = Session.client("my-client")
server = Session.server("my-server")

client_setup = client.start()
server_setup = server.start()
server.receive_control(client_setup)
client.receive_control(server_setup)
print(client.established, server.established)
```

購読状態は `Session.subscription_cleanup_ready(request_id)` が `True` を返してから
`Session.forget_subscription(request_id)` で回収する。PUBLISH_DONE を保留している間は、
終端済みでも回収できない。送信データストリームを閉じ、終端を通知してから回収する。

## moqt.loc

LOC (Low Overhead Media Container) のプロパティ codec。プロパティ ID の偶奇で値の型が決まり、
偶数 ID は vi64、奇数 ID は長さ付きバイト列である。

```python
from moqt import loc

properties = loc.Properties()
properties.add(loc.TIMESTAMP, 1_234_567)
properties.add(loc.TIMESCALE, 90000)
properties.add(loc.VIDEO_FRAME_MARKING, b"\x80")

encoded = properties.encode()
decoded, consumed = loc.Properties.decode(encoded)
print(decoded.timestamp, decoded.timescale, decoded.video_frame_marking)
```

## moqt.msf

MSF (MOQT Streaming Format) のカタログとタイムラインの codec。カタログは draft の MUST に
照らして検証され、違反は `ValueError` になる。

CMAF のトラックには `packaging` に `cmaf` を指定する。Shaka Player との互換性のため、
カタログや delta 更新の読み込みと組み立てでは旧称 `chunk-per-object` も受け付ける。
書き出すときは `cmaf` に正規化する。

```python
from moqt import msf

catalog = msf.Catalog.parse(
    '{"version":"draft-02","tracks":[{"name":"video","packaging":"loc","isLive":true}]}'
)
print(catalog.tracks)

# delta 更新を適用する
catalog.apply_delta(
    '{"deltaUpdate":[{"op":"remove","tracks":[{"name":"video"}]}],"generatedAt":1234}'
)
print(catalog.encode())

# タイムラインの圧縮方式は MSF_COMPRESSION property の値で指定する。
# decode 側は magic byte による自動判定をしない
timeline = msf.MediaTimeline()
timeline.add(1000, 1, 2, 0)
encoded = timeline.encode(compression=msf.COMPRESSION_GZIP)
print(msf.MediaTimeline.decode(encoded, compression=msf.COMPRESSION_GZIP).entries)
```

Track 識別子 (`namespace--track`) の相互変換 (`parse_name` / `serialize_name`)、
メディアタイムラインとイベントタイムライン、JSON 文字列を経由しないカタログの組み立て、
MSF_COMPRESSION による gzip 圧縮にも対応する。メディア PTS は i64 であり負値を扱える。
`Catalog.decode_with_variables` と `DeltaUpdate.decode_with_variables` は、展開した JSON に
fragment の変数置換を適用してから読み込む。
詳細は [SKILL.md](../skills/moqt-py/SKILL.md) を参照。

### CMAF トラックのイベントと初期化データ

`Track.emsg` に、そのトラックが運ぶ可能性のある Event Message box を宣言できる。
`Emsg` の `value` を省略すると同じ `scheme_id_uri` のすべての値に、`""` を指定すると
空文字列だけに一致する。宣言は受信側へのヒントであり、宣言にないイベントも届き得る。

```python
from moqt import msf

catalog = msf.Catalog()
catalog.add_init_data(msf.InitData("init", "0x0D", kind="track-property"))
video = msf.Track("video", "cmaf", True)
video.init_ref = "init"
video.role = "video"
video.codec = "av01"
video.bitrate = 1_000_000
video.framerate = 30.0
video.emsg = [msf.Emsg("urn:example:cue", "start")]
catalog.add_track(video)
print(msf.Catalog.decode(catalog.encode()).tracks[0]["emsg"])
```

`cmaf` の `init_ref` には `inline` の初期化データを使える。上の例のように
`track-property` を参照する場合は、`role` が `video` なら `0x0D`、`audio` なら
`0x0F` を指定する。同じ `alt_group` に属する CMAF トラックでは `packaging_metadata` の
`streamMapping` を `group` (既定値) または `object` に統一する。

コンテンツを保護する場合は、`DrmSystem` に認可サーバーの `authz_url` (`DrmUrl`) と
DRM システムが要求する `robustness` (文字列) も指定できる。ClearKey では `system_id` に
`msf.CMSF_CLEARKEY_SYSTEM_ID` を使う。`msf.CMSF_COMMON_SYSTEM_ID` は共通形式の PSSH box 用である。

`Track.auth_info` の `cat` scheme の値は `AuthInfo.cat_token_value()` で認可トークンの
バイト列へデコードできる。`cat` 以外の scheme や Base64 として不正な値では `None` になる。

## moqt.c4m

C4M (Common Access Token for MoQ) のトークンと DPoP proof の codec。署名と検証には
aws-lc-rs を使う。CBOR / COSE / JWK / JWS compact の低レベル API も公開している。

```python
from moqt import c4m

# `example.com` の `video-` prefix を PUBLISH できるスコープを組み立てる
scope = c4m.MoqtScope([c4m.MoqtAction.PUBLISH])
scope.namespace_match(c4m.NamespaceMatch.match(c4m.Match.exact(b"example.com")))
scope.track = c4m.Match.prefix(b"video-")
claim = c4m.MoqtClaim()
claim.scope(scope)

# CAT トークンを compact 形式で発行する
builder = c4m.CatTokenBuilder()
builder.issuer("https://auth.example.com")
builder.audience("https://relay.example.com")
builder.expiration(1_700_086_400.0)
builder.moqt(claim)
key = c4m.CoseKey.symmetric(bytes(range(32)))
token_text = builder.build_compact(key)

# 検証と認可
token = c4m.CatToken.decode(token_text)
token.verify(key)
assert token.claims.authorize(c4m.MoqtAction.PUBLISH, (b"example.com",), b"video-hd")
```

付録 A のテストベクタは `tests/test_c4m.py` で固定している。

## moqt.moq

WebTransport (WT-H3 / WT-H2)、QUIC 直接接続、QMux 接続で MOQT セッションを張る client。
接続方式は `Transport` で選ぶ (省略時は WT-H3)。

`Client` は構築時に `moqt://` URI の authority、path、query を検証する。
パーセントエンコードが不正、または authority に userinfo がある場合は `ValueError` になる。
URL の長さが `moqt.moqt.MAX_MOQT_URL_LENGTH` (8,192 バイト) を超える場合も `ValueError` になる。
fragment は解釈せず、接続先や SETUP には含めない。

```python
import asyncio

from moqt.moq import Client


async def main() -> None:
    # verify_peer=False は自己署名証明書を使う開発時の設定
    client = Client(url="moqt://127.0.0.1:4433/webtransport", verify_peer=False)
    await client.connect()
    print(client.established)

    # Track を購読し、届いたオブジェクトを順に処理する
    subscription = await client.subscribe([b"moqt-py", b"test"], b"video")
    async for obj in subscription.objects():
        print(obj.group_id, obj.object_id, len(obj.payload), obj.status)

    await client.close()


asyncio.run(main())
```

Track を配信する場合は `Client.publish` が返す `Publication` からオブジェクトを送る。

```python
publication = await client.publish([b"moqt-py", b"test"], b"video", 1)
await publication.send_object(0, 0, b"payload")
await publication.close()
```

`moqt.moq` は低レベル API も隠さない。`Client.runtime` と `Client.session` で接続が駆動して
いるランタイムと状態機械を直接扱え、`Client.on_event` ですべてのイベントを到着順に観測できる。
生のストリーム操作とデータグラム送信も公開している。

## moqt.moq.testing

E2E テスト向けの server と pytest fixture。`moqt.moq` は client だけを公開するため、
client の相手役はこのパッケージに置いている。

pytest の rootdir の `conftest.py` で宣言する。

```python
pytest_plugins = ["moqt.moq.testing"]
```

fixture は `moq_certificates` / `moq_transport` / `moq_server` / `moq_client_factory` /
`moq_pair` の 5 つである。`moq_transport` を上書きすると suite 全体の接続方式を変えられる。
`Server` は WT-H3 / WT-H2 / QUIC 直接接続 / QMux 接続のすべてに対応しており、
`Transport.Quic` を選ぶと同じテストを QUIC で実行できる。QUIC では接続が address 単位に
なるため、`ServerSession.session_id` は `QUIC_SESSION_ID` (0) になる。

```python
from moqt.moq import Publication
from moqt.moq.testing import MOQTPair, SubscriptionRequest, collect_objects, wait_until


async def test_objects_are_delivered(moq_pair: MOQTPair) -> None:
    """server が送ったオブジェクトを client が受け取れることを確認する。"""
    published: list[Publication] = []

    async def on_subscribe(request: SubscriptionRequest) -> None:
        published.append(await request.subscribe_ok(1))

    moq_pair.server.on_subscribe(on_subscribe)

    subscription = await moq_pair.client.subscribe([b"ns"], b"video")
    await wait_until(lambda: bool(published))
    await published[0].send_object(1, 0, b"hello")

    received = await collect_objects(subscription.objects(), 1, 5.0)
    assert received[0].payload == b"hello"
```

`Server` を直接起動することもできる。`certfile` と `keyfile` には WebTransport のサーバー
証明書を指定し、開発用の自己署名証明書は `generate_certificates` が書き出す。

```python
import asyncio

from moqt.moq.testing import Server, SubscriptionRequest


async def main() -> None:
    server = Server(host="127.0.0.1", port=4433, certfile="cert.pem", keyfile="key.pem")

    async def on_subscribe(request: SubscriptionRequest) -> None:
        # SUBSCRIBE_OK を返して配信を開始する
        publication = await request.subscribe_ok(1)
        await publication.send_object(0, 0, b"hello")
        await publication.close()

    server.on_subscribe(on_subscribe)
    await server.start()
    await server.run()


asyncio.run(main())
```

非同期 fixture を使うため `pytest-asyncio` が必要である。`asyncio_mode` は `auto` でも
`strict` でも動作する。

```bash
uv add "moqt-py[testing]"
```
