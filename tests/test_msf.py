"""`moqt.msf` のカタログとタイムラインの codec テスト。"""

import base64
import gzip
import json

import pytest
from moqt import msf
from moqt.msf import (
    Accessibility,
    AuthInfo,
    Buffers,
    Catalog,
    CloneTrack,
    ContentProtection,
    DeltaUpdate,
    DrmSystem,
    DrmUrl,
    Emsg,
    EventTimeline,
    InitData,
    MediaTimeline,
    RemoveTrack,
    Template,
    Track,
    Uri,
)

# このライブラリが対応する MSF のバージョン (draft-ietf-moq-msf-02 §5.1.1)。
SUPPORTED_VERSION = "draft-02"

# 最小のカタログ。tracks は必須である (draft-ietf-moq-msf-02 §5.1.4)。
MINIMAL_CATALOG = '{"version":"draft-02","tracks":[]}'

# トラック 1 件を持つカタログ。
ONE_TRACK_CATALOG = (
    '{"version":"draft-02","tracks":[{"name":"video","packaging":"loc","isLive":true}]}'
)

# トラックを 1 件追加する delta 更新。
# delta 更新は generatedAt を必須とする (draft-ietf-moq-msf-02 §5.3)。
ADD_AUDIO = (
    '{"deltaUpdate":[{"op":"add","tracks":[{"name":"audio","packaging":"loc","isLive":true}]}],'
    '"generatedAt":1234}'
)


def test_msf_version_matches_the_supported_draft() -> None:
    """
    対応する MSF のバージョンが draft-02 であることを確認する。

    カタログの version と一致しない文書は decode が拒否する。
    """
    assert msf.MSF_VERSION == SUPPORTED_VERSION


def test_catalog_track_name_is_catalog() -> None:
    """
    カタログを配信する Track 名が `catalog` であることを確認する。

    (draft-ietf-moq-msf-02 §5 (Catalog))
    """
    assert msf.CATALOG_TRACK_NAME == b"catalog"


def test_catalog_round_trips_through_json() -> None:
    """
    カタログが decode と encode で往復することを確認する。

    トラックのフィールド名は draft の表記のままで読める。
    """
    catalog = Catalog.decode(ONE_TRACK_CATALOG.encode())

    assert catalog.version == SUPPORTED_VERSION
    assert catalog.is_complete is False
    assert catalog.generated_at is None
    assert catalog.tracks == [{"name": "video", "packaging": "loc", "isLive": True}]
    assert catalog.encode() == ONE_TRACK_CATALOG.encode()


def test_catalog_round_trips_through_gzip() -> None:
    """
    gzip で圧縮したカタログを、MSF_COMPRESSION を指定して decode できることを確認する。

    圧縮の有無は MSF_COMPRESSION property が伝えるため、decode 側は magic byte で
    自動判定しない (draft-ietf-moq-msf-02 §5.5 (Catalog Compression) /
    §12.1.1 (Compression Signaling))。
    """
    catalog = Catalog.parse(MINIMAL_CATALOG)

    compressed = catalog.encode(compression=msf.COMPRESSION_GZIP)

    # gzip の magic number で圧縮されていることを確認する (RFC 1952 §2.3.1)。
    assert compressed[:2] == b"\x1f\x8b"
    assert Catalog.decode(compressed, compression=msf.COMPRESSION_GZIP) == catalog

    # 非圧縮として渡した場合は展開せず、JSON として解釈できないため拒否する
    with pytest.raises(ValueError, match="invalid MSF catalog"):
        Catalog.decode(compressed, compression=msf.COMPRESSION_NONE)


def test_msf_rejects_an_unsupported_compression() -> None:
    """
    MSF_COMPRESSION の未サポート値 (2 以上) を拒否することを確認する。

    draft-ietf-moq-msf-02 §12.1.1 (Compression Signaling) は 0 (uncompressed) と
    1 (GZIP) を全実装が MUST support すると定める。
    """
    catalog_data = MINIMAL_CATALOG.encode()

    with pytest.raises(ValueError, match="unsupported MSF compression value: 2"):
        Catalog.decode(catalog_data, compression=2)
    with pytest.raises(ValueError, match="unsupported MSF compression value: 2"):
        MediaTimeline().encode(compression=2)
    with pytest.raises(ValueError, match="unsupported MSF compression value: 2"):
        EventTimeline().encode(compression=2)


def test_catalog_reports_optional_members_as_empty() -> None:
    """
    publishTracks と initDataList が省略されたカタログで空列を返すことを確認する。

    draft-ietf-moq-msf-02 §5.1.5 と §5.1.7 は空配列の省略を許すため、
    読み出し側は欠落を空列として扱う必要がある。
    """
    catalog = Catalog.parse(MINIMAL_CATALOG)

    assert catalog.publish_tracks == []
    assert catalog.init_data_list == []


def test_catalog_reads_optional_members() -> None:
    """
    publishTracks と initDataList を持つカタログを読めることを確認する。

    (draft-ietf-moq-msf-02 §5.1.5 (Publish tracks) / §5.1.7 (Initialization Data List))
    """
    catalog = Catalog.parse(
        '{"version":"draft-02","tracks":[],'
        '"publishTracks":[{"name":"p","packaging":"loc","isLive":true}],'
        '"initDataList":[{"id":"init","type":"inline","data":"AAAA"}]}'
    )

    assert catalog.publish_tracks == [{"name": "p", "packaging": "loc", "isLive": True}]
    assert catalog.init_data_list == [{"id": "init", "type": "inline", "data": "AAAA"}]


def test_catalog_accepts_surrogate_pair_escapes() -> None:
    """
    BMP 外の文字をサロゲートペアでエスケープしたカタログを読めることを確認する。

    `json.dumps` の既定値は BMP 外の文字を 12 文字のサロゲートペアへエスケープする。
    JSON のパーサはこれを結合して 1 文字として読まなければならない
    (RFC 8259 §7 (String))。
    """
    name = "\U00010000"
    document = json.dumps(
        {
            "version": SUPPORTED_VERSION,
            "tracks": [{"name": name, "packaging": "loc", "isLive": True}],
        }
    )
    assert "\\ud800\\udc00" in document

    catalog = Catalog.parse(document)

    assert catalog.tracks == [{"name": name, "packaging": "loc", "isLive": True}]


def test_catalog_rejects_an_unsupported_version() -> None:
    """
    対応しない version のカタログを拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.1.1 (MSF version))
    """
    with pytest.raises(ValueError, match="unsupported MSF catalog version: draft-99"):
        Catalog.parse('{"version":"draft-99","tracks":[]}')


def test_catalog_rejects_a_delta_update_document() -> None:
    """
    delta 更新の文書を `Catalog` で読もうとした場合に拒否することを確認する。

    完全カタログと delta 更新は別の型で扱う。
    """
    with pytest.raises(ValueError, match="the document is a delta update"):
        Catalog.parse(ADD_AUDIO)


def test_catalog_apply_delta_adds_a_track() -> None:
    """
    delta 更新を適用してトラックを追加できることを確認する。

    操作は配列順に適用される (draft-ietf-moq-msf-02 §5.1.6 (Delta update))。
    """
    catalog = Catalog.parse(ONE_TRACK_CATALOG)

    catalog.apply_delta(ADD_AUDIO)

    assert [track["name"] for track in catalog.tracks] == ["video", "audio"]


def test_catalog_apply_delta_rejects_a_full_catalog_document() -> None:
    """
    delta 更新を期待する `apply_delta` に完全カタログを渡した場合に拒否することを確認する。
    """
    catalog = Catalog.parse(MINIMAL_CATALOG)

    with pytest.raises(ValueError, match="expected a delta update document"):
        catalog.apply_delta(ONE_TRACK_CATALOG)


def test_catalog_apply_delta_rejects_add_to_a_complete_catalog() -> None:
    """
    isComplete が真のカタログへのトラック追加を拒否することを確認する。

    draft-ietf-moq-msf-02 §5.1.3 (Is Complete): "no new tracks will be added to
    the catalog" である。
    """
    catalog = Catalog.parse('{"version":"draft-02","isComplete":true,"tracks":[]}')

    with pytest.raises(ValueError, match="catalog is complete"):
        catalog.apply_delta(ADD_AUDIO)


def test_catalog_apply_delta_finds_tracks_by_the_catalog_namespace() -> None:
    """
    カタログのネームスペースを省略したトラック参照を解決することを確認する。

    draft-ietf-moq-msf-02 §5.2.2 (Track namespace): トラックが namespace を
    省略した場合はカタログトラック自身のネームスペースを継承する。
    """
    catalog = Catalog.parse(
        '{"version":"draft-02","tracks":'
        '[{"name":"video","namespace":"ns","packaging":"loc","isLive":true}]}'
    )
    remove = '{"deltaUpdate":[{"op":"remove","tracks":[{"name":"video"}]}],"generatedAt":1234}'

    catalog.apply_delta(remove, "ns")

    assert catalog.tracks == []


def test_catalog_apply_delta_reports_a_track_that_cannot_be_resolved() -> None:
    """
    ネームスペースを与えなければ解決できないトラック参照を拒否することを確認する。

    同じカタログでも `namespace` を渡すかどうかで参照の解決結果が変わる。
    """
    catalog = Catalog.parse(
        '{"version":"draft-02","tracks":'
        '[{"name":"video","namespace":"ns","packaging":"loc","isLive":true}]}'
    )
    remove = '{"deltaUpdate":[{"op":"remove","tracks":[{"name":"video"}]}],"generatedAt":1234}'

    with pytest.raises(ValueError, match="delta remove: track 'video' not found"):
        catalog.apply_delta(remove)


def test_catalog_apply_delta_is_atomic_on_failure() -> None:
    """
    delta 更新が途中で失敗した場合にカタログが適用前の状態へ保たれることを確認する。

    draft-ietf-moq-msf-02 §5.1.6 (Delta update) の操作は逐次適用されるが、
    moqt-rs は複製へ適用して成功時のみ差し替えるため、失敗した呼び出しは
    カタログを変更しない。
    """
    catalog = Catalog.parse(MINIMAL_CATALOG)
    # 1 件目の add は成功し、2 件目の remove は存在しないトラックを指す
    delta = (
        '{"deltaUpdate":['
        '{"op":"add","tracks":[{"name":"video","packaging":"loc","isLive":true}]},'
        '{"op":"remove","tracks":[{"name":"missing"}]}],'
        '"generatedAt":1234}'
    )

    with pytest.raises(ValueError, match="delta remove: track 'missing' not found"):
        catalog.apply_delta(delta)

    # 失敗した呼び出しは 1 件目の add ごと取り消し、カタログを変更しない
    assert [track["name"] for track in catalog.tracks] == []


def test_delta_update_reads_its_operations() -> None:
    """
    delta 更新の操作列を draft のフィールド名で読み出せることを確認する。

    操作の種別は `op`、対象のトラックは `tracks` に入る。
    """
    delta = DeltaUpdate.parse(ADD_AUDIO)

    assert delta.operations == {
        "deltaUpdate": [
            {"op": "add", "tracks": [{"name": "audio", "packaging": "loc", "isLive": True}]}
        ],
        "generatedAt": 1234,
    }
    assert delta.generated_at == 1234


def test_delta_update_rejects_a_full_catalog_document() -> None:
    """
    完全カタログの文書を `DeltaUpdate` で読もうとした場合に拒否することを確認する。
    """
    with pytest.raises(ValueError, match="the document is a full catalog"):
        DeltaUpdate.parse(MINIMAL_CATALOG)


def test_delta_update_rejects_an_empty_operation_list() -> None:
    """
    操作が 1 件も無い delta 更新を拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.1.6 (Delta update))
    """
    with pytest.raises(ValueError, match="delta update MUST contain at least one operation"):
        DeltaUpdate.parse('{"deltaUpdate":[],"generatedAt":0}')


def test_catalog_builds_tracks_without_json() -> None:
    """
    JSON 文字列を経由せずにトラックを組み立ててカタログを encode できることを確認する。

    draft は name / packaging / isLive を必須とし、残りを任意のフィールドとして定義する
    (draft-ietf-moq-msf-02 §5.2 (Track Object Fields))。
    """
    catalog = Catalog()
    catalog.generated_at = 1234
    track = Track("video", "loc", True)
    track.role = "video"
    track.codec = "av01"
    track.bitrate = 1_000_000
    # role 'video' は framerate を要求する (draft-ietf-moq-msf-02 §5.2.4.1)
    track.framerate = 30.0
    catalog.add_track(track)

    # encode した JSON を読み直し、draft のフィールド名で値が入っていることを確認する
    encoded = Catalog.decode(catalog.encode())

    assert encoded.generated_at == 1234
    assert encoded.is_complete is False
    assert encoded.tracks == [
        {
            "name": "video",
            "packaging": "loc",
            "isLive": True,
            "role": "video",
            "codec": "av01",
            "framerate": 30.0,
            "bitrate": 1_000_000,
        }
    ]


def test_catalog_builds_a_media_timeline_track() -> None:
    """
    depends と mimeType を持つ mediatimeline トラックを組み立てられることを確認する。

    draft-ietf-moq-msf-02 §7.2 (Media Timeline Catalog requirements) は mediatimeline の
    トラックに depends と mimeType "application/json" を要求する。テンプレートは
    §5.2.15 (Template) の 6 要素の JSON 配列として書き出される。
    """
    catalog = Catalog()
    # depends のトラック名は同じカタログ内の 1 トラックを指さなければならない
    # (draft-ietf-moq-msf-02 §5.2.15 (Dependencies))。
    catalog.add_track(Track("video", "loc", True))
    track = Track("timeline", "mediatimeline", True)
    track.depends = ["video"]
    track.mime_type = "application/json"
    track.template = Template(1000, 33, 1, 0, 1, 2, 5000, 33)
    catalog.add_track(track)

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks == [
        {"name": "video", "packaging": "loc", "isLive": True},
        {
            "name": "timeline",
            "packaging": "mediatimeline",
            "isLive": True,
            "depends": ["video"],
            "template": [1000, 33, [1, 0], [1, 2], 5000, 33],
            "mimeType": "application/json",
        },
    ]


def test_catalog_builds_a_track_with_the_v02_fields() -> None:
    """
    draft-ietf-moq-msf-02 で追加されたフィールドと renderGroup の依存を書き出せることを確認する。

    packagingMetadata / accessibleWindowTime / keyframeSpacing は v02 で追加された。
    depends の要素は track name (str) または renderGroup (int) を取る
    (draft-ietf-moq-msf-02 §5.2.5 (Packaging metadata) / §5.2.15 (Dependencies) /
    §5.2.45 (Accessible Window Time) / §5.2.46 (Keyframe Spacing))。
    """
    catalog = Catalog()
    # depends の track name / renderGroup は同じカタログ内の 1 トラックを指さなければ
    # ならない (draft-ietf-moq-msf-02 §5.2.15 (Dependencies))。
    base = Track("base", "loc", True)
    base.render_group = 7
    catalog.add_track(base)
    track = Track("video", "loc", True)
    track.packaging_metadata = "vendor=example"
    track.accessible_window_time = 5000
    track.keyframe_spacing = 2000
    track.depends = ["base", 7]
    catalog.add_track(track)

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks == [
        {"name": "base", "packaging": "loc", "isLive": True, "renderGroup": 7},
        {
            "name": "video",
            "packaging": "loc",
            "packagingMetadata": "vendor=example",
            "isLive": True,
            "accessibleWindowTime": 5000,
            "keyframeSpacing": 2000,
            "depends": ["base", 7],
        },
    ]


def test_catalog_builds_a_track_with_buffers_and_init_data() -> None:
    """
    バッファと初期化データを持つトラックを組み立てられることを確認する。

    initRef は initDataList の id を指さなければならない
    (draft-ietf-moq-msf-02 §5.2.14 (Initialization reference))。
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.buffers = Buffers(target=100, min=50, max=200)
    track.init_ref = "init"
    catalog.add_track(track)
    catalog.add_init_data(InitData("init", "AAAA"))

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks == [
        {
            "name": "video",
            "packaging": "loc",
            "isLive": True,
            "buffers": {"target": 100, "min": 50, "max": 200},
            "initRef": "init",
        }
    ]
    assert encoded.init_data_list == [{"id": "init", "type": "inline", "data": "AAAA"}]


def test_init_data_carries_its_kind() -> None:
    """
    初期化データの種別を保持して往復できることを確認する。

    draft-ietf-moq-msf-02 §5.1.7 (Initialization Data List) の `type` は `inline` /
    `track-property` / `object-property` のいずれかである。
    """
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "0x11", kind="track-property"))

    encoded = Catalog.decode(catalog.encode())

    assert encoded.init_data_list == [{"id": "init", "type": "track-property", "data": "0x11"}]
    assert InitData("init", "0x11", kind="track-property") == InitData(
        "init", "0x11", kind="track-property"
    )


def test_init_data_rejects_an_unknown_kind() -> None:
    """draft が定めない種別の初期化データを登録時に拒否することを確認する。"""
    catalog = Catalog()

    with pytest.raises(ValueError, match="unknown MSF initData type 'bogus'"):
        catalog.add_init_data(InitData("init", "AAAA", kind="bogus"))


def test_catalog_builds_a_track_with_auth_info_and_accessibility() -> None:
    """
    認可情報と accessibility 記述子を持つトラックを組み立てられることを確認する。

    authInfo の値は scheme 固有の JSON 値であり、そのまま書き出される
    (draft-ietf-moq-msf-02 §5.2.42 (Authorization Info) / §5.2.44 (Accessibility))。
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.auth_info = [AuthInfo("bearer", b'{"token":"abc"}')]
    track.accessibility = [Accessibility("urn:example:scheme", "value")]
    catalog.add_track(track)

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks[0]["authInfo"] == {"bearer": {"token": "abc"}}
    assert encoded.tracks[0]["accessibility"] == [
        {"scheme": "urn:example:scheme", "value": "value"}
    ]


def test_auth_info_decodes_a_cat_token_value() -> None:
    """
    authInfo の `cat` scheme の値を認可トークンのバイト列へデコードできることを確認する。

    `authInfo` の `cat` の値は URI の `cat` パラメータと同じく Base64 で符号化された
    C4M トークンである (draft-ietf-moq-msf-02 §5.2.42 (Authorization Info) /
    §11.1.1 (Reserved fragment parameters))。値は JSON 文字列として保持されるため、
    デコードは JSON 文字列の内側に対して行う。
    """
    token = bytes(range(8))
    encoded = base64.b64encode(token).decode("ascii")

    info = AuthInfo("cat", json.dumps(encoded).encode())

    assert info.cat_token_value() == token
    # `cat` 以外の scheme は認可トークンとして解釈しない
    assert AuthInfo("bearer", b'"token"').cat_token_value() is None
    # JSON 文字列でない値はデコード対象にしない
    assert AuthInfo("cat", b'{"token":"x"}').cat_token_value() is None
    # Base64 として解釈できない値は None になる
    assert AuthInfo("cat", b'"not-base64!"').cat_token_value() is None
    # 空のトークンは認可トークンとして扱わない
    assert AuthInfo("cat", b'""').cat_token_value() is None


def test_catalog_builds_a_publish_track() -> None:
    """
    publishTracks へトラックを追加できることを確認する。

    (draft-ietf-moq-msf-02 §5.1.5 (Publish tracks))
    """
    catalog = Catalog()
    catalog.add_publish_track(Track("publish", "loc", True))

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks == []
    assert encoded.publish_tracks == [{"name": "publish", "packaging": "loc", "isLive": True}]


def test_builders_repr_omit_rust_option_notation() -> None:
    """
    構築 API の repr が Rust の Option 表記を含まないことを確認する。

    repr は対話環境やログ、テストの失敗メッセージに出る。省略できる値は Python と
    同じ `None` と表示され、値があるときは値そのものが表示される
    (draft-ietf-moq-msf-02 §5.1.6 (Delta update) / §5.2.9 (Buffers))。
    """
    # 省略できる値を持つ API は、値があるときは値そのもの、無いときは None と表示される
    assert repr(RemoveTrack("video", "ns")) == "RemoveTrack(name=video, namespace=ns)"
    assert repr(RemoveTrack("video")) == "RemoveTrack(name=video, namespace=None)"
    assert repr(Buffers(100, 50, 200)) == "Buffers(target=100, min=50, max=200)"
    assert repr(Buffers(100)) == "Buffers(target=100, min=None, max=None)"
    assert repr(Buffers()) == "Buffers(target=None, min=None, max=None)"

    # 省略できる値を持たない API の repr にも Rust の Option 表記が現れない
    builders = [
        Track("video", "loc", True),
        CloneTrack("clone", "video"),
        InitData("init", "AA=="),
        Template(1000, 33, 1, 0, 1, 2, 5000, 33),
        AuthInfo("bearer", b"{}"),
        Accessibility("urn:example:scheme", "value"),
        Catalog(),
        DeltaUpdate(),
    ]
    for builder in builders:
        assert "Some(" not in repr(builder)


def test_builders_repr_use_python_bool_notation() -> None:
    """
    構築 API の repr が Rust の bool 表記を含まないことを確認する。

    repr は対話環境やログ、テストの失敗メッセージに出る。bool の値は Python と
    同じ `True` / `False` と表示される
    (draft-ietf-moq-msf-02 §5.1.3 (Is Complete) / §5.2.7 (Is Live))。
    """
    # bool を持つ API は、どちらの値でも Python と同じ True / False と表示される
    assert repr(Track("video", "loc", True)) == "Track(name=video, packaging=loc, is_live=True)"
    assert repr(Track("video", "loc", False)) == "Track(name=video, packaging=loc, is_live=False)"

    catalog = Catalog()
    assert repr(catalog) == f"Catalog(version={SUPPORTED_VERSION}, tracks=0, is_complete=False)"

    # is_complete を真にした場合も Python の True と表示される
    catalog.is_complete = True
    assert repr(catalog) == f"Catalog(version={SUPPORTED_VERSION}, tracks=0, is_complete=True)"

    # bool を持たない API の repr にも Rust の bool 表記が現れない
    builders = [
        CloneTrack("clone", "video"),
        RemoveTrack("video", "ns"),
        InitData("init", "AA=="),
        Buffers(100, 50, 200),
        Template(1000, 33, 1, 0, 1, 2, 5000, 33),
        AuthInfo("bearer", b"{}"),
        Accessibility("urn:example:scheme", "value"),
        DeltaUpdate(),
        MediaTimeline(),
        EventTimeline(),
        Uri.parse("moqt://example.com/live#msf:room-1--video"),
    ]
    for builder in builders:
        assert "true" not in repr(builder)
        assert "false" not in repr(builder)


def test_catalog_rejects_an_unknown_packaging() -> None:
    """
    未知の packaging を持つトラックの追加を拒否することを確認する。

    draft-ietf-moq-msf-02 §5.2.4 (Packaging) Table 4 が許容値を定める。
    """
    catalog = Catalog()

    with pytest.raises(ValueError, match="unknown MSF packaging 'bogus'"):
        catalog.add_track(Track("video", "bogus", True))


def test_catalog_accepts_catalog_and_cmaf_packaging() -> None:
    """
    カタログと CMAF の packaging、SAP type を往復できることを確認する。

    `catalog` は draft-ietf-moq-msf-02 §5.2.4 (Packaging)、`cmaf` は
    draft-ietf-moq-cmsf-02 §3.7.1 (CMAF packaging type) の値である。cmaf の track は
    initRef を必須とし、SAP type は Group が 1〜2、Object が 1 以上である
    (draft-ietf-moq-cmsf-02 §3.1 / §3.7.4)。
    """
    catalog = Catalog()
    cmaf = Track("video", "cmaf", True)
    cmaf.init_ref = "init"
    cmaf.max_grp_sap_starting_type = 2
    cmaf.max_obj_sap_starting_type = 3
    catalog.add_track(cmaf)
    catalog.add_track(Track("sub", "catalog", True))
    catalog.add_init_data(InitData("init", "AAAA"))

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks == [
        {
            "name": "video",
            "packaging": "cmaf",
            "isLive": True,
            "initRef": "init",
            "maxGrpSapStartingType": 2,
            "maxObjSapStartingType": 3,
        },
        {"name": "sub", "packaging": "catalog", "isLive": True},
    ]


def test_cmaf_video_accepts_a_video_config_track_property() -> None:
    """
    CMAF の映像トラックで初期化データを Track property から参照できることを確認する。

    draft-ietf-moq-cmsf-02 §3.1 は inline に加えて、role が video のときは
    VIDEO_CONFIG (0x0D) を、audio のときは AUDIO_CONFIG (0x0F) を許す。
    """
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "0x0D", kind="track-property"))
    track = Track("video", "cmaf", True)
    track.init_ref = "init"
    track.role = "video"
    track.codec = "av01"
    track.bitrate = 1_000_000
    track.framerate = 30.0
    catalog.add_track(track)

    decoded = Catalog.decode(catalog.encode())

    assert decoded.tracks[0]["initRef"] == "init"
    assert decoded.init_data_list == [{"id": "init", "type": "track-property", "data": "0x0D"}]


def test_cmaf_video_requires_framerate() -> None:
    """CMSF-02 §3.7.2 Table 3 は role が video のトラックに framerate を要求する。"""
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "AAAA"))
    track = Track("video", "cmaf", True)
    track.init_ref = "init"
    track.role = "video"
    track.codec = "av01"
    track.bitrate = 1_000_000
    catalog.add_track(track)

    with pytest.raises(ValueError, match="role 'video' MUST specify framerate"):
        catalog.encode()


def test_cmaf_alt_group_requires_the_same_stream_mapping() -> None:
    """
    同じ altGroup の CMAF トラックで streamMapping が異なる場合を拒否することを確認する。

    draft-ietf-moq-cmsf-02 §3.5 / §3.7.3 では省略時の値は group なので、
    片方だけ object を指定した場合も不一致になる。
    """
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "AAAA"))
    for name, metadata in (("high", None), ("low", "streamMapping=object")):
        track = Track(name, "cmaf", True)
        track.init_ref = "init"
        track.alt_group = 1
        track.packaging_metadata = metadata
        catalog.add_track(track)

    with pytest.raises(ValueError, match="altGroup 1 MUST use the same streamMapping"):
        catalog.encode()


def test_emsg_distinguishes_an_absent_value_from_an_empty_value() -> None:
    """CMSF-02 §3.7.5.1 では value の省略は任意の値に、空文字列は空文字列だけに一致する。"""
    any_value = Emsg("urn:example:cue")
    empty = Emsg("urn:example:cue", "")
    start = Emsg("urn:example:cue", "start")

    assert any_value.matches("urn:example:cue", "start")
    assert not any_value.matches("urn:example:other", "start")
    assert empty.matches("urn:example:cue", "")
    assert not empty.matches("urn:example:cue", "start")
    assert start.matches("urn:example:cue", "start")
    assert not start.matches("urn:example:cue", "end")


def test_cmaf_emsg_round_trips_and_can_be_overridden_on_clone() -> None:
    """
    CMSF-02 §3.7.5.1 の emsg をカタログと delta 更新で往復できることを確認する。

    clone の断片で emsg を省略した場合だけ親の宣言を継承する。明示した場合は
    親の宣言に追記せず、配列全体を置き換える (draft-ietf-moq-msf-02 §5.1.6)。
    """
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "AAAA"))
    parent = Track("video", "cmaf", True)
    parent.init_ref = "init"
    parent.emsg = [Emsg("urn:example:cue"), Emsg("urn:example:other", "")]
    catalog.add_track(parent)
    decoded = Catalog.decode(catalog.encode())
    assert decoded.tracks[0]["emsg"] == [
        {"schemeIdUri": "urn:example:cue"},
        {"schemeIdUri": "urn:example:other", "value": ""},
    ]

    clone = CloneTrack("low", "video")
    clone.emsg = [Emsg("urn:example:cue", "start")]
    delta = DeltaUpdate()
    delta.clone_tracks([CloneTrack("high", "video"), clone])
    decoded.apply_delta_update(DeltaUpdate.decode(delta.encode()))

    assert decoded.tracks[1]["emsg"] == decoded.tracks[0]["emsg"]
    assert decoded.tracks[2]["emsg"] == [{"schemeIdUri": "urn:example:cue", "value": "start"}]


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        ([], "empty array"),
        ([Emsg("urn:example:cue", "a"), Emsg("urn:example:cue", "a")], "overlapping entries"),
        ([Emsg("urn:example:cue"), Emsg("urn:example:cue", "a")], "overlapping entries"),
    ],
)
def test_cmaf_rejects_empty_or_overlapping_emsg(entries: list[Emsg], reason: str) -> None:
    """CMSF-02 §3.7.5.1 は空配列と同じイベントに一致する複数の宣言を禁止する。"""
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "AAAA"))
    track = Track("video", "cmaf", True)
    track.init_ref = "init"
    track.emsg = entries
    catalog.add_track(track)

    with pytest.raises(ValueError, match=reason):
        catalog.encode()


def test_non_cmaf_track_ignores_emsg_on_decode_but_rejects_it_on_encode() -> None:
    """
    CMSF-02 §3.7.5.1 の emsg は cmaf 専用である。moqt-rs は他の packaging では
    受信した宣言を未知のフィールドとして扱うが、送信側での指定は拒否する。
    """
    decoded = Catalog.parse(
        '{"version":"draft-02","tracks":[{"name":"video","packaging":"loc","isLive":true,'
        '"emsg":[{"schemeIdUri":"urn:example:cue"}]}]}'
    )
    assert "emsg" not in decoded.tracks[0]

    catalog = Catalog()
    track = Track("video", "loc", True)
    track.emsg = [Emsg("urn:example:cue")]
    catalog.add_track(track)
    with pytest.raises(ValueError, match="MUST NOT have emsg"):
        catalog.encode()


def test_catalog_decodes_chunk_per_object_as_cmaf() -> None:
    """
    旧称で配信されたカタログを読み込み、正式な packaging で書き出すことを確認する。

    moqt-rs の d6dfac4 は Shaka Player との互換性のために `chunk-per-object` を
    受け付ける。出力には draft-ietf-moq-cmsf-02 §3.7.1 が定める `cmaf` を使う。
    """
    catalog = Catalog.decode(
        b'{"version":"draft-02","tracks":[{"name":"video","packaging":"chunk-per-object",'
        b'"isLive":true,"initRef":"init"}],'
        b'"initDataList":[{"id":"init","type":"inline","data":"AAAA"}]}'
    )

    assert catalog.tracks[0]["packaging"] == "cmaf"
    assert json.loads(catalog.encode())["tracks"][0]["packaging"] == "cmaf"


def test_catalog_normalizes_chunk_per_object_on_add() -> None:
    """
    JSON を経由せずに追加したトラックでも、旧称を `cmaf` に正規化することを確認する。

    `Track` の変換は moqt-rs の JSON デコーダを通らないため、受理する値を揃える。
    """
    catalog = Catalog()
    track = Track("video", "chunk-per-object", True)
    track.init_ref = "init"
    catalog.add_track(track)
    catalog.add_init_data(InitData("init", "AAAA"))

    assert json.loads(catalog.encode())["tracks"][0]["packaging"] == "cmaf"


def test_catalog_accepts_locmaf_packaging() -> None:
    """
    LOCMAF draft-02 が追加した packaging を往復できることを確認する。

    draft-einarsson-moq-locmaf-02 §5 (Catalog Signaling) は MSF の packaging の
    許容値に `locmaf` を追加する。locmaf の track は cmaf と同じく initRef を必須とし、
    packagingMetadata に version キーを持つ MUST がある (同 §5)。
    LOCMAF の version は catalog の version とは独立に管理される。
    この仕様は draft 由来であり、将来変更される可能性がある。
    """
    catalog = Catalog()
    locmaf = Track("video", "locmaf", True)
    locmaf.init_ref = "init"
    locmaf.packaging_metadata = "version=0.4"
    locmaf.max_grp_sap_starting_type = 2
    locmaf.max_obj_sap_starting_type = 3
    catalog.add_track(locmaf)
    catalog.add_init_data(InitData("init", "AAAA"))

    encoded = Catalog.decode(catalog.encode())

    assert encoded.tracks == [
        {
            "name": "video",
            "packaging": "locmaf",
            "isLive": True,
            "initRef": "init",
            "packagingMetadata": "version=0.4",
            "maxGrpSapStartingType": 2,
            "maxObjSapStartingType": 3,
        },
    ]


def test_catalog_rejects_locmaf_without_a_version() -> None:
    """
    packagingMetadata に version キーを持たない locmaf の track を encode 時に
    拒否することを確認する。

    draft-einarsson-moq-locmaf-02 §5 (Catalog Signaling): "A locmaf track MUST
    carry packagingMetadata with a version key."
    """
    catalog = Catalog()
    track = Track("video", "locmaf", True)
    track.init_ref = "init"
    catalog.add_track(track)
    catalog.add_init_data(InitData("init", "AAAA"))

    with pytest.raises(
        ValueError,
        match="packaging 'locmaf' MUST specify packagingMetadata with a version key",
    ):
        catalog.encode()


def test_catalog_accepts_content_protection() -> None:
    """
    CMSF-02 の Content Protection を組み立てて往復できることを確認する。

    draft-ietf-moq-cmsf-02 §5.2.1 (Content Protections): root の contentProtections は
    refID / defaultKID / scheme / drmSystem を持つ。§5.2.1.4.4 / §5.2.1.4.6 で
    drmSystem に任意の authzURL と robustness が加わった。
    §5.2.2 (Content Protection Reference IDs): 保護された track は
    contentProtectionRefIDs で entry を参照する。
    この仕様は draft 由来であり、将来変更される可能性がある。
    """
    catalog = Catalog()
    catalog.add_content_protection(
        ContentProtection(
            "cp-0",
            ["11111111-1111-1111-1111-111111111111"],
            "cenc",
            DrmSystem(
                "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
                la_url=DrmUrl("https://license.example.com/widevine", kind="license"),
                pssh="AAAAHGZ0eXBjbWYy",
                authz_url=DrmUrl("https://auth.example.com/authorize", kind="token"),
                robustness="HW_SECURE_ALL",
            ),
        )
    )
    video = Track("video", "cmaf", True)
    video.init_ref = "init"
    video.content_protection_ref_ids = ["cp-0"]
    catalog.add_track(video)
    catalog.add_init_data(InitData("init", "AAAA"))

    encoded = Catalog.decode(catalog.encode())

    assert encoded.content_protections == [
        {
            "refID": "cp-0",
            "defaultKID": ["11111111-1111-1111-1111-111111111111"],
            "scheme": "cenc",
            "drmSystem": {
                "systemID": "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
                "laURL": {
                    "url": "https://license.example.com/widevine",
                    "type": "license",
                },
                "pssh": "AAAAHGZ0eXBjbWYy",
                "authzURL": {"url": "https://auth.example.com/authorize", "type": "token"},
                "robustness": "HW_SECURE_ALL",
            },
        }
    ]
    assert encoded.tracks == [
        {
            "name": "video",
            "packaging": "cmaf",
            "isLive": True,
            "initRef": "init",
            "contentProtectionRefIDs": ["cp-0"],
        }
    ]
    # 平文のカタログは root の contentProtections を持たない
    plain = Catalog()
    plain.add_track(Track("video", "loc", True))
    assert Catalog.decode(plain.encode()).content_protections == []


def test_clearkey_system_id_differs_from_the_common_pssh_system_id() -> None:
    """CMSF-02 §5.4 ではカタログの DRM システムと PSSH の形式で別の UUID を使う。"""
    assert msf.CMSF_CLEARKEY_SYSTEM_ID == "e2719d58-a985-b3c9-781a-b030af78d30e"
    assert msf.CMSF_COMMON_SYSTEM_ID == "1077efec-c0b2-4d02-ace3-3c1e52e2fb4b"


def test_drm_system_keeps_pssh_as_the_fourth_positional_argument() -> None:
    """
    CMSF-02 §5.2.1.4 では authzURL が PSSH の前にあるが、既存の呼び出しで
    第 4 引数の PSSH が認可サーバーの URL と解釈されないことを確認する。
    """
    drm = DrmSystem(msf.CMSF_CLEARKEY_SYSTEM_ID, None, None, "AAAA")
    assert drm.pssh == "AAAA"
    assert drm.authz_url is None
    assert drm.robustness is None

    # 認可情報を含み得る URL も PSSH もログに残さない。
    drm.authz_url = DrmUrl("https://auth.example.com/authorize")
    assert "auth.example.com" not in repr(drm)
    assert "AAAA" not in repr(drm)


def test_catalog_rejects_an_empty_authorization_url() -> None:
    """CMSF-02 §5.2.1.4.4 の authzURL も laURL や certURL と同じく空の URL を拒否する。"""
    catalog = Catalog()
    catalog.add_content_protection(
        ContentProtection(
            "cp-0",
            ["11111111-1111-1111-1111-111111111111"],
            "cenc",
            DrmSystem(msf.CMSF_CLEARKEY_SYSTEM_ID, authz_url=DrmUrl("")),
        )
    )

    with pytest.raises(ValueError, match="drmSystem URL MUST NOT be empty"):
        catalog.encode()


def test_catalog_rejects_an_unknown_content_protection_scheme() -> None:
    """
    CMSF が許容しない保護スキームを追加時に拒否することを確認する。

    draft-ietf-moq-cmsf-02 §5.2.1.3 (Scheme) が許容するのは cenc と cbcs だけであり、
    cbc1 / cens は同 draft の Table 10 にない。
    """
    catalog = Catalog()

    with pytest.raises(ValueError, match="unknown CMSF content protection scheme 'cbc1'"):
        catalog.add_content_protection(
            ContentProtection(
                "cp-0",
                ["11111111-1111-1111-1111-111111111111"],
                "cbc1",
                DrmSystem("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"),
            )
        )


def test_catalog_rejects_a_content_protection_ref_id_without_an_entry() -> None:
    """
    root に登録の無い contentProtectionRefIDs を指すトラックを encode 時に拒否する
    ことを確認する。

    draft-ietf-moq-cmsf-02 §5.2.2 (Content Protection Reference IDs): track の
    contentProtectionRefIDs は同じカタログの contentProtections の refID を指す。
    """
    catalog = Catalog()
    video = Track("video", "cmaf", True)
    video.init_ref = "init"
    video.content_protection_ref_ids = ["cp-missing"]
    catalog.add_track(video)
    catalog.add_init_data(InitData("init", "AAAA"))

    with pytest.raises(
        ValueError,
        match="references contentProtectionRefIDs 'cp-missing'",
    ):
        catalog.encode()


def test_catalog_requires_a_cert_url_for_fairplay() -> None:
    """
    FairPlay の systemID を持つ Content Protection に certURL が無い場合を encode 時に
    拒否することを確認する。

    draft-ietf-moq-cmsf-02 §5.2.1.4.3 (Certificate URL): サーバー証明書を要求する DRM
    システムでは certURL が必須であり、仕様が名指しする FairPlay のシステム ID は
    CMSF_FAIRPLAY_SYSTEM_ID である (同 Table 12)。
    """
    catalog = Catalog()
    catalog.add_content_protection(
        ContentProtection(
            "cp-0",
            ["11111111-1111-1111-1111-111111111111"],
            "cbcs",
            DrmSystem(msf.CMSF_FAIRPLAY_SYSTEM_ID),
        )
    )
    video = Track("video", "cmaf", True)
    video.init_ref = "init"
    video.content_protection_ref_ids = ["cp-0"]
    catalog.add_track(video)
    catalog.add_init_data(InitData("init", "AAAA"))

    with pytest.raises(ValueError, match="with the FairPlay systemID MUST have certURL"):
        catalog.encode()


def test_sap_type_timeline_requires_exactly_one_media_track_name() -> None:
    """CMSF-02 §3.8.2 により、SAP Type timeline の depends に複数の名前は指定できない。"""
    catalog = Catalog()
    catalog.add_init_data(InitData("init", "AAAA"))
    for name in ("high", "low"):
        track = Track(name, "cmaf", True)
        track.init_ref = "init"
        catalog.add_track(track)
    timeline = Track("sap", "eventtimeline", True)
    timeline.event_type = "org.ietf.moq.cmsf.sap"
    timeline.depends = ["high", "low"]
    catalog.add_track(timeline)

    with pytest.raises(ValueError, match="depends containing exactly one media track name"):
        catalog.encode()


def test_catalog_rejects_event_type_outside_an_event_timeline() -> None:
    """
    packaging が eventtimeline でないトラックの eventType を encode 時に拒否することを確認する。

    draft-ietf-moq-msf-02 §5.2.6 (Event timeline type): "This field MUST NOT be used
    if the packaging value is not \"eventtimeline\"."
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.event_type = "com.example.event"
    catalog.add_track(track)

    with pytest.raises(ValueError, match="eventType MUST NOT be used"):
        catalog.encode()


def test_catalog_rejects_target_latency_and_buffers_together() -> None:
    """
    targetLatency と buffers を同時に持つトラックを encode 時に拒否することを確認する。

    draft-ietf-moq-msf-02 §5.2.9 (Target latency) / §5.2.9 (Buffers) はどちらか一方
    だけを許す。
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.target_latency = 100
    track.buffers = Buffers(target=100)
    catalog.add_track(track)

    with pytest.raises(ValueError, match="targetLatency and buffers MUST NOT be present together"):
        catalog.encode()


def test_catalog_rejects_a_track_duration_on_a_live_track() -> None:
    """
    ライブトラックの trackDuration を encode 時に拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.2.36 (Track duration))
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.track_duration = 10_000
    catalog.add_track(track)

    with pytest.raises(ValueError, match="trackDuration MUST NOT be included"):
        catalog.encode()


def test_catalog_rejects_a_media_timeline_track_without_depends() -> None:
    """
    depends を持たない mediatimeline トラックを encode 時に拒否することを確認する。

    (draft-ietf-moq-msf-02 §7.2 (Media Timeline Catalog requirements))
    """
    catalog = Catalog()
    catalog.add_track(Track("timeline", "mediatimeline", True))

    with pytest.raises(ValueError, match="mediatimeline track MUST have a 'depends' attribute"):
        catalog.encode()


def test_catalog_rejects_a_duplicated_track_name() -> None:
    """
    同じネームスペースで名前が重複するトラックを encode 時に拒否することを確認する。

    draft-ietf-moq-msf-02 §5.2.3 (Track name): "Within the catalog, track names MUST
    be unique per namespace."
    """
    catalog = Catalog()
    catalog.add_track(Track("video", "loc", True))
    catalog.add_track(Track("video", "loc", True))

    with pytest.raises(ValueError, match="duplicate track name 'video'"):
        catalog.encode()


def test_catalog_rejects_an_init_ref_without_init_data() -> None:
    """
    initDataList に無い id を指す initRef を encode 時に拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.2.14 (Initialization reference))
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.init_ref = "missing"
    catalog.add_track(track)

    with pytest.raises(ValueError, match="initRef 'missing' does not match any initDataList id"):
        catalog.encode()


def test_catalog_rejects_an_auth_info_value_that_is_not_a_json_value() -> None:
    """
    JSON として解釈できない authInfo の値を encode 時に拒否することを確認する。

    値は scheme 固有の単独の JSON 値でなければならない
    (draft-ietf-moq-msf-02 §5.2.42 (Authorization Info))。
    """
    invalid_json = Catalog()
    track = Track("video", "loc", True)
    track.auth_info = [AuthInfo("bearer", b"not json")]
    invalid_json.add_track(track)

    with pytest.raises(ValueError, match="JSON parse error"):
        invalid_json.encode()

    # UTF-8 でない値も JSON 値にはなり得ない
    invalid_utf8 = Catalog()
    track = Track("video", "loc", True)
    track.auth_info = [AuthInfo("bearer", b"\xff")]
    invalid_utf8.add_track(track)

    with pytest.raises(ValueError, match="authInfo value is not valid UTF-8"):
        invalid_utf8.encode()


def test_template_resolves_entries() -> None:
    """
    テンプレートから n 番目のエントリを計算できることを確認する。

    式は `resolve_timeline_template` と同じである (draft-ietf-moq-msf-02 §7.4.1)。
    """
    template = Template(1000, 33, 1, 0, 1, 2, 5000, 33)

    assert template.resolve_entry(0) == (1000, 1, 0, 5000)
    assert template.resolve_entry(3) == (1099, 4, 6, 5099)
    # i64 の範囲を超える計算は `None` になる
    overflow = Template(2**63 - 1, 2**63 - 1, 0, 0, 0, 0, 0, 0)
    assert overflow.resolve_entry(2) is None


def test_template_resolves_negative_media_times() -> None:
    """
    メディア PTS が負のテンプレートも計算できることを確認する。

    draft-ietf-moq-msf-02 §7.4.1 (Template Format) の media time は i64 の整数であり、
    負値を許す。
    """
    template = Template(-1000, 33, 0, 0, 0, 0, 0, 0)

    assert template.resolve_entry(0) == (-1000, 0, 0, 0)
    assert template.resolve_entry(2) == (-934, 0, 0, 0)

    # 関数版も負のメディア PTS を受け付ける
    assert msf.resolve_timeline_template([-1000, 33, [0, 0], [0, 0], 0, 0], 2) == (
        -934,
        0,
        0,
        0,
    )

    # i64 の範囲を超える入力は受け付けない
    with pytest.raises(OverflowError):
        Template(2**63, 0, 0, 0, 0, 0, 0, 0)


def test_delta_update_builds_operations_without_json() -> None:
    """
    JSON 文字列を経由せずに delta 更新の操作列を組み立てて encode できることを確認する。

    操作は追加した順に配列へ並ぶ (draft-ietf-moq-msf-02 §5.1.6 (Delta update))。
    """
    delta = DeltaUpdate()
    delta.generated_at = 99
    delta.add_tracks([Track("audio", "loc", True)])
    delta.remove_tracks([RemoveTrack("video")])
    delta.clone_tracks([CloneTrack("video-low", "video")])

    encoded = DeltaUpdate.decode(delta.encode())

    assert encoded.generated_at == 99
    assert encoded.operations == {
        "deltaUpdate": [
            {"op": "add", "tracks": [{"name": "audio", "packaging": "loc", "isLive": True}]},
            {"op": "remove", "tracks": [{"name": "video"}]},
            {"op": "clone", "tracks": [{"name": "video-low", "parentName": "video"}]},
        ],
        "generatedAt": 99,
    }


def test_delta_update_adds_removes_and_clones_tracks_in_a_catalog() -> None:
    """
    組み立てた delta 更新をカタログへ適用できることを確認する。

    操作は配列順に適用されるため、複製は親トラックが残っているうちに行う
    (draft-ietf-moq-msf-02 §5.1.6 (Delta update))。複製したトラックは親の属性を継承する。
    """
    catalog = Catalog()
    catalog.add_track(Track("video", "loc", True))
    catalog.add_track(Track("audio", "loc", True))

    delta = DeltaUpdate()
    delta.clone_tracks([CloneTrack("video-low", "video")])
    delta.remove_tracks([RemoveTrack("audio")])
    delta.add_tracks([Track("text", "loc", True)])

    catalog.apply_delta_update(delta)

    assert [track["name"] for track in catalog.tracks] == ["video", "video-low", "text"]
    assert catalog.tracks[1] == {"name": "video-low", "packaging": "loc", "isLive": True}
    # 適用後のカタログも encode でき、同じ内容が読み直せる
    assert Catalog.decode(catalog.encode()).tracks == catalog.tracks


def test_delta_update_clone_overrides_an_inherited_attribute() -> None:
    """
    複製で再定義した属性が親の値を上書きすることを確認する。

    draft-ietf-moq-msf-02 §5.1.6 (Delta update): "Attributes redefined in the track
    object override inherited values."
    """
    catalog = Catalog()
    parent = Track("video", "loc", True)
    parent.label = "main"
    catalog.add_track(parent)

    clone = CloneTrack("video-low", "video")
    clone.label = "low"
    delta = DeltaUpdate()
    delta.clone_tracks([clone])

    catalog.apply_delta_update(delta)

    assert catalog.tracks[1]["label"] == "low"
    assert catalog.tracks[0]["label"] == "main"


def test_delta_update_normalizes_chunk_per_object_on_clone() -> None:
    """
    複製時に旧称で上書きした packaging も `cmaf` で書き出すことを確認する。

    `CloneTrack` は省略した属性を親から継承するので、`Track` とは変換処理が異なる。
    """
    clone = CloneTrack("video-low", "video")
    clone.packaging = "chunk-per-object"
    delta = DeltaUpdate()
    delta.clone_tracks([clone])

    assert json.loads(delta.encode())["deltaUpdate"][0]["tracks"][0]["packaging"] == "cmaf"


def test_delta_update_clone_overrides_content_protection_ref_ids() -> None:
    """
    複製で再定義した content_protection_ref_ids が親の値を上書きすることを確認する。

    draft-ietf-moq-cmsf-02 §5.2.2 (Content Protection Reference IDs): clone の断片でも
    contentProtectionRefIDs を指定でき、省略した場合は親から継承する
    (draft-ietf-moq-msf-02 §5.1.6 (Delta update))。
    """
    catalog = Catalog()
    for ref_id in ("cp-0", "cp-1"):
        catalog.add_content_protection(
            ContentProtection(
                ref_id,
                ["11111111-1111-1111-1111-111111111111"],
                "cenc",
                DrmSystem("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"),
            )
        )
    parent = Track("video", "cmaf", True)
    parent.init_ref = "init"
    parent.content_protection_ref_ids = ["cp-0"]
    catalog.add_track(parent)
    catalog.add_init_data(InitData("init", "AAAA"))

    clone = CloneTrack("video-low", "video")
    clone.content_protection_ref_ids = ["cp-1"]
    delta = DeltaUpdate()
    delta.clone_tracks([clone])

    catalog.apply_delta_update(delta)

    assert catalog.tracks[1]["contentProtectionRefIDs"] == ["cp-1"]
    assert catalog.tracks[0]["contentProtectionRefIDs"] == ["cp-0"]


def test_delta_update_finds_a_track_by_the_catalog_namespace() -> None:
    """
    カタログのネームスペースを省略した参照を namespace で解決することを確認する。

    draft-ietf-moq-msf-02 §5.2.2 (Track namespace): トラックが namespace を省略した
    場合はカタログトラック自身のネームスペースを継承する。
    """
    catalog = Catalog()
    track = Track("video", "loc", True)
    track.namespace = "ns"
    catalog.add_track(track)

    delta = DeltaUpdate()
    delta.remove_tracks([RemoveTrack("video")])

    catalog.apply_delta_update(delta, "ns")

    assert catalog.tracks == []


def test_delta_update_rejects_an_empty_operation_list_on_encode() -> None:
    """
    操作を 1 つも追加していない delta 更新の encode を拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.3 (Delta updates))
    """
    with pytest.raises(ValueError, match="delta update MUST contain at least one operation"):
        DeltaUpdate().encode()


def test_delta_update_rejects_an_unknown_packaging() -> None:
    """
    未知の packaging を持つトラックの追加を拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.2.4 (Packaging) Table 4)
    """
    delta = DeltaUpdate()

    with pytest.raises(ValueError, match="unknown MSF packaging 'bogus'"):
        delta.add_tracks([Track("audio", "bogus", True)])


def test_delta_update_rejects_a_clone_of_a_missing_parent() -> None:
    """
    存在しない親トラックを指す複製の適用を拒否することを確認する。

    (draft-ietf-moq-msf-02 §5.1.6 (Delta update))
    """
    catalog = Catalog()
    delta = DeltaUpdate()
    delta.clone_tracks([CloneTrack("video-low", "missing")])

    with pytest.raises(ValueError, match="delta clone: parent track 'missing' not found"):
        catalog.apply_delta_update(delta)


def test_delta_update_rejects_a_clone_with_an_invalid_language() -> None:
    """
    複製で再定義した言語タグが BCP 47 に反する場合の適用を拒否することを確認する。

    draft-ietf-moq-msf-02 §5.2.33 (Language): lang は BCP 47 言語タグでなければ
    ならない (MUST)。親から継承した値だけでなく複製で再定義した値も検証される。
    拒否された更新はカタログを変更しない。
    """
    catalog = Catalog()
    catalog.add_track(Track("video", "loc", True))
    clone = CloneTrack("video-low", "video")
    # プライマリ言語サブタグに使えない `_` を含む不正な言語タグ
    clone.lang = "ja_JP"
    delta = DeltaUpdate()
    delta.clone_tracks([clone])

    with pytest.raises(ValueError, match="invalid language tag 'ja_JP'"):
        catalog.apply_delta_update(delta)

    assert [track["name"] for track in catalog.tracks] == ["video"]


def test_delta_update_rejects_an_add_to_a_complete_catalog() -> None:
    """
    isComplete が真のカタログへのトラック追加を拒否することを確認する。

    draft-ietf-moq-msf-02 §5.1.3 (Is Complete): "no new tracks will be added to
    the catalog"
    """
    catalog = Catalog()
    catalog.is_complete = True
    delta = DeltaUpdate()
    delta.add_tracks([Track("audio", "loc", True)])

    with pytest.raises(ValueError, match="catalog is complete"):
        catalog.apply_delta_update(delta)


def test_media_timeline_round_trips() -> None:
    """
    メディアタイムラインが encode と decode で往復することを確認する。

    フォーマットは `[[pts_ms, [group_id, object_id], wallclock_ms], ...]` である。
    (draft-ietf-moq-msf-02 §7.1 (Media Timeline track payload))
    """
    timeline = MediaTimeline()
    timeline.add(1000, 1, 2, 0)
    timeline.add(1040, 1, 3, 1234)

    encoded = timeline.encode()
    decoded = MediaTimeline.decode(encoded)

    assert encoded == b"[[1000,[1,2],0],[1040,[1,3],1234]]"
    assert decoded.entries == [(1000, 1, 2, 0), (1040, 1, 3, 1234)]
    assert len(decoded) == 2
    assert decoded == timeline


def test_media_timeline_round_trips_negative_media_pts() -> None:
    """
    負のメディア PTS を持つメディアタイムラインが往復することを確認する。

    draft-ietf-moq-msf-02 §7.1 (Media Timeline track payload) の pts_ms は i64 の整数で
    あり、負値を許す。順序は非減少でなければならない。
    """
    timeline = MediaTimeline()
    timeline.add(-500, 1, 2, 0)
    timeline.add(0, 1, 3, 0)

    encoded = timeline.encode()
    decoded = MediaTimeline.decode(encoded)

    assert encoded == b"[[-500,[1,2],0],[0,[1,3],0]]"
    assert decoded.entries == [(-500, 1, 2, 0), (0, 1, 3, 0)]

    # i64 の範囲を超えるメディア PTS は受け付けない
    with pytest.raises(OverflowError):
        MediaTimeline().add(2**63, 0, 0, 0)


def test_media_timeline_round_trips_through_gzip() -> None:
    """
    gzip で圧縮したメディアタイムラインを、MSF_COMPRESSION を指定して decode できることを
    確認する。gzip の magic byte による自動展開は行わない。

    (draft-ietf-moq-msf-02 §7.1 (Media Timeline track payload) /
    §12.1.1 (Compression Signaling))
    """
    timeline = MediaTimeline()
    timeline.add(1000, 1, 2, 0)

    compressed = timeline.encode(compression=msf.COMPRESSION_GZIP)

    # gzip の magic number で圧縮されていることを確認する (RFC 1952 §2.3.1)。
    assert compressed[:2] == b"\x1f\x8b"
    assert MediaTimeline.decode(compressed, compression=msf.COMPRESSION_GZIP).entries == [
        (1000, 1, 2, 0)
    ]

    # 非圧縮として渡した場合は展開せず、JSON として解釈できないため拒否する
    with pytest.raises(ValueError, match="invalid MSF catalog"):
        MediaTimeline.decode(compressed, compression=msf.COMPRESSION_NONE)


def test_media_timeline_rejects_a_malformed_document() -> None:
    """
    メディアタイムラインとして不正な JSON を拒否することを確認する。

    エントリは 3 要素の配列でなければならない。
    """
    with pytest.raises(ValueError, match="invalid MSF catalog"):
        MediaTimeline.decode(b"[[1000]]")


def test_event_timeline_round_trips() -> None:
    """
    イベントタイムラインが encode と decode で往復することを確認する。

    エントリは `L` (Location) / `T` (wallclock ms) / `M` (media PTS ms) の
    いずれか 1 つと `data` を持つ。
    (draft-ietf-moq-msf-02 §8.1 (Event Timeline data format))
    """
    timeline = EventTimeline()
    timeline.add_location(1, 2, '{"kind":"a"}')
    timeline.add_wallclock(99, '{"kind":"b"}')
    timeline.add_media_pts(5, '{"kind":"c"}')

    encoded = timeline.encode()
    decoded = EventTimeline.decode(encoded)

    assert decoded.entries == [
        {"L": [1, 2], "data": {"kind": "a"}},
        {"T": 99, "data": {"kind": "b"}},
        {"M": 5, "data": {"kind": "c"}},
    ]
    assert len(decoded) == 3
    assert decoded == timeline


def test_event_timeline_round_trips_negative_media_pts() -> None:
    """
    負のメディア PTS を持つイベントタイムラインが往復することを確認する。

    draft-ietf-moq-msf-02 §8.2 (Event Timeline data format) の `M` は i64 の整数であり、
    負値を許す。
    """
    timeline = EventTimeline()
    timeline.add_media_pts(-5, '{"kind":"a"}')

    assert EventTimeline.decode(timeline.encode()).entries == [{"M": -5, "data": {"kind": "a"}}]

    # i64 の範囲を超えるメディア PTS は受け付けない
    with pytest.raises(OverflowError):
        EventTimeline().add_media_pts(2**63, "{}")


def test_event_timeline_round_trips_through_gzip() -> None:
    """
    gzip で圧縮したイベントタイムラインを、MSF_COMPRESSION を指定して decode できることを
    確認する。gzip の magic byte による自動展開は行わない。

    (draft-ietf-moq-msf-02 §12.1.1 (Compression Signaling))
    """
    timeline = EventTimeline()
    timeline.add_wallclock(99, '{"kind":"b"}')

    compressed = timeline.encode(compression=msf.COMPRESSION_GZIP)

    assert compressed[:2] == b"\x1f\x8b"
    assert EventTimeline.decode(compressed, compression=msf.COMPRESSION_GZIP).entries == [
        {"T": 99, "data": {"kind": "b"}}
    ]

    # 非圧縮として渡した場合は展開せず、JSON として解釈できないため拒否する
    with pytest.raises(ValueError, match="invalid MSF catalog"):
        EventTimeline.decode(compressed, compression=msf.COMPRESSION_NONE)


def test_event_timeline_rejects_data_that_is_not_json() -> None:
    """
    エントリの `data` が JSON として不正な場合に encode を拒否することを確認する。

    v02 は `data` を単一の JSON 値として扱い、object に限定しない
    (draft-ietf-moq-msf-02 §8.1 (Event Timeline data format))。
    """
    timeline = EventTimeline()
    timeline.add_location(1, 2, "{")

    with pytest.raises(ValueError, match="JSON parse error"):
        timeline.encode()

    # JSON として妥当なら object 以外の値も往復する
    null_timeline = EventTimeline()
    null_timeline.add_location(1, 2, "null")
    assert EventTimeline.decode(null_timeline.encode()).entries == [{"L": [1, 2], "data": None}]


def test_uri_splits_the_track_identifier() -> None:
    """
    MSF URI の fragment からネームスペースと Track 名を取り出すことを確認する。

    ネームスペースの要素は `-`、Track 名は `--` で区切る。
    (draft-ietf-moq-msf-02 §11.1.2 (MSF Namespace-Name String Encoding))
    """
    uri = Uri.parse("moqt://example.com/live#msf:room-1--video")

    assert uri.authority == "example.com"
    assert uri.path == "/live"
    assert uri.query is None
    assert uri.namespace == [b"room", b"1"]
    assert uri.track_name == b"video"


def test_uri_keeps_the_query_separate_from_the_fragment() -> None:
    """
    `?` 以降の query が fragment と混ざらないことを確認する。

    (draft-ietf-moq-msf-02 §11.1 (URL construction and interpretation))
    """
    uri = Uri.parse("moqt://example.com/live?token=abc#msf:ns--video")

    assert uri.query == "token=abc"
    assert uri.namespace == [b"ns"]
    assert uri.track_name == b"video"


def test_uri_reads_reserved_fragment_parameters() -> None:
    """
    fragment の予約パラメータを型付きで取り出せることを確認する。

    draft-ietf-moq-msf-02 §11.1.1 (Reserved fragment parameters) の
    connection / wallclock-range / mediatime-range / location-range を検証する。
    """
    uri = Uri.parse(
        "moqt://example.com/live#msf:ns--video"
        "&connection=wt&connection=q"
        "&wallclock-range=10-20&mediatime-range=30-&location-range=1.2-3"
    )

    assert uri.parameters[0] == ("connection", "wt")
    assert uri.connection_types() == ["webtransport", "quic"]
    assert uri.wallclock_ranges() == [(10, 20)]
    # 終端を省略した range は open range として `None` になる。
    assert uri.mediatime_ranges() == [(30, None)]
    assert uri.location_ranges() == [
        {"start_group_id": 1, "start_object_id": 2, "end_group_id": 3, "end_object_id": None}
    ]
    assert uri.parameter_values("connection") == ["wt", "q"]


def test_uri_rejects_a_uri_without_a_fragment() -> None:
    """
    fragment を持たない URI を拒否することを確認する。

    `#` 以降が無いと Track を特定できない。
    """
    with pytest.raises(ValueError, match="MSF URI is missing a fragment"):
        Uri.parse("moqt://example.com/live")


def test_uri_rejects_a_scheme_other_than_moqt() -> None:
    """
    `moqt://` 以外の scheme を拒否することを確認する。

    (draft-ietf-moq-msf-02 §11.1 (URL construction and interpretation))
    """
    with pytest.raises(ValueError, match="MOQT URI must use the 'moqt://' scheme"):
        Uri.parse("https://example.com/live#msf:ns--video")


def test_uri_rejects_userinfo() -> None:
    """
    authority に userinfo を含む MSF URI を拒否することを確認する。

    RFC 3986 §3.2.1 (User Information) は `user:password` 形式を deprecated とし、
    受け取った reference 中の userinfo を拒否する選択を許す。moqt-rs はこの選択を採る。
    """
    with pytest.raises(ValueError, match="MOQT URI authority MUST NOT contain userinfo"):
        Uri.parse("moqt://user:pass@example.com/live#msf:ns--video")


def test_uri_rejects_a_fragment_without_the_msf_prefix() -> None:
    """
    fragment が `msf:` で始まらない場合に拒否することを確認する。
    """
    with pytest.raises(ValueError, match="MSF fragment must start with 'msf:'"):
        Uri.parse("moqt://example.com/live#ns--video")


def test_uri_rejects_a_track_identifier_without_a_separator() -> None:
    """
    Track 名の区切り (`--`) が無い識別子を拒否することを確認する。

    区切りが無いとネームスペースと Track 名を分けられない。
    """
    with pytest.raises(ValueError, match="MissingSeparator"):
        Uri.parse("moqt://example.com/live#msf:video")


def test_parse_fragment_pairs_keeps_the_order_and_duplicates() -> None:
    """
    fragment を `&` 区切りのパラメータ列として分解することを確認する。

    同名のパラメータは出現順に並ぶ。
    (draft-ietf-moq-msf-02 §11.1.1 (Reserved fragment parameters))
    """
    assert msf.parse_fragment_pairs("a=1&b=2&a=3") == [("a", "1"), ("b", "2"), ("a", "3")]


def test_parse_fragment_pairs_skips_the_track_identifier() -> None:
    """
    `msf:` で始まる fragment では先頭要素を track-identifier として読み飛ばすことを確認する。

    track-identifier は `=` を含み得るため、先頭要素を変数ペアとして解釈すると
    変数名の文字種検証で誤って拒否してしまう
    (draft-ietf-moq-msf-02 §11.1 (URL construction and interpretation) /
    §5.4 (Variable Substitution))。
    """
    # `=` を含まない track-identifier は従来どおり読み飛ばされる
    assert msf.parse_fragment_pairs("msf:ns--catalog&name=video") == [("name", "video")]
    # `=` を含む先頭要素も track-identifier として扱い、変数ペアにしない
    assert msf.parse_fragment_pairs("msf:ns--track=name&name=video") == [("name", "video")]
    # `msf:` で始まらない fragment は先頭要素も変数ペアとして扱う
    assert msf.parse_fragment_pairs("name=video&name=audio") == [
        ("name", "video"),
        ("name", "audio"),
    ]


def test_catalog_decode_with_variables_substitutes_after_decompression() -> None:
    """
    gzip で圧縮したカタログを展開し、変数置換してから読み込むことを確認する。

    decode_with_variables は展開、変数置換、JSON の decode の順に処理する
    (draft-ietf-moq-msf-02 §5.4 (Variable Substitution) /
    §5.5 (Catalog Compression))。圧縮方式は MSF_COMPRESSION property の値で指定し、
    magic byte による自動判定は行わない。
    """
    document = (
        b'{"version":"draft-02","tracks":[{"name":"%name%","packaging":"loc","isLive":true}]}'
    )
    compressed = gzip.compress(document)

    catalog = Catalog.decode_with_variables(
        compressed,
        "msf:ns--catalog&name=video",
        compression=msf.COMPRESSION_GZIP,
    )

    assert catalog.tracks == [{"name": "video", "packaging": "loc", "isLive": True}]
    # 非圧縮として渡すと展開せず、変数置換の対象にならない
    with pytest.raises(ValueError, match="invalid MSF catalog"):
        Catalog.decode_with_variables(
            compressed,
            "msf:ns--catalog&name=video",
            compression=msf.COMPRESSION_NONE,
        )


def test_delta_update_decode_with_variables_substitutes_after_decompression() -> None:
    """
    gzip で圧縮した delta 更新も展開後に変数置換して読み込めることを確認する。

    (draft-ietf-moq-msf-02 §5.4 (Variable Substitution) /
    §5.5 (Catalog Compression))
    """
    document = (
        b'{"deltaUpdate":[{"op":"add","tracks":[{"name":"%name%","packaging":"loc",'
        b'"isLive":true}]}],"generatedAt":1234}'
    )
    compressed = gzip.compress(document)

    delta = DeltaUpdate.decode_with_variables(
        compressed,
        "msf:ns--catalog&name=audio",
        compression=msf.COMPRESSION_GZIP,
    )
    catalog = Catalog()
    catalog.apply_delta_update(delta)

    assert catalog.tracks == [{"name": "audio", "packaging": "loc", "isLive": True}]
    # 完全カタログの文書を渡した場合は Catalog を使うよう促す
    with pytest.raises(ValueError, match="full catalog"):
        DeltaUpdate.decode_with_variables(
            gzip.compress(ONE_TRACK_CATALOG.encode()),
            "msf:ns--catalog",
            compression=msf.COMPRESSION_GZIP,
        )


def test_resolve_catalog_variables_substitutes_fragment_values() -> None:
    """
    カタログ中の変数参照を fragment のパラメータで置き換えることを確認する。

    (draft-ietf-moq-msf-02 §5.4 (Variable Substitution))
    """
    document = (
        b'{"version":"draft-02","tracks":[{"name":"%name%","packaging":"loc","isLive":true}]}'
    )

    resolved = msf.resolve_catalog_variables(document, "msf:ns--catalog&name=video")

    assert b'"name":"video"' in resolved
    assert Catalog.decode(resolved).tracks == [
        {"name": "video", "packaging": "loc", "isLive": True}
    ]


def test_resolve_timeline_template_computes_entries() -> None:
    """
    media timeline template から n 番目のエントリを計算することを確認する。

    式は `media_time = start_media_time + delta_media_time * n`、
    `group_id = start_group_id + delta_group_id * n`、
    `object_id = start_object_id + delta_object_id * n`、
    `wallclock = start_wallclock + delta_wallclock * n` である
    (draft-ietf-moq-msf-02 §7.4.1)。
    """
    template = [1000, 33, [1, 0], [1, 2], 5000, 33]

    assert msf.resolve_timeline_template(template, 0) == (1000, 1, 0, 5000)
    assert msf.resolve_timeline_template(template, 3) == (1099, 4, 6, 5099)


def test_resolve_timeline_template_rejects_a_short_array() -> None:
    """要素数が 6 でない template を拒否することを確認する。"""
    with pytest.raises(ValueError, match="6 elements"):
        msf.resolve_timeline_template([1000, 33], 0)


def test_resolve_timeline_template_reports_overflow_as_none() -> None:
    """計算が overflow する場合は `None` を返すことを確認する。"""
    template = [2**63 - 1, 2**63 - 1, [0, 0], [0, 0], 0, 0]

    assert msf.resolve_timeline_template(template, 2) is None


def test_parse_msf_fragment_splits_the_identifier_and_parameters() -> None:
    """
    `msf:` prefix 付きの fragment を namespace と Track 名とパラメータへ分解する。

    (draft-ietf-moq-msf-02 §11.1 (URL construction and interpretation))
    """
    namespace, track_name, parameters = msf.parse_msf_fragment("msf:room-1--video&x=1&y=2")

    assert namespace == [b"room", b"1"]
    assert track_name == b"video"
    assert parameters == [("x", "1"), ("y", "2")]


def test_parse_msf_fragment_rejects_a_missing_prefix() -> None:
    """`msf:` prefix の無い入力を拒否することを確認する。"""
    with pytest.raises(ValueError, match="msf:"):
        msf.parse_msf_fragment("room-1--video")


def test_parse_name_and_serialize_name_round_trip() -> None:
    """
    Track 識別子と namespace + Track 名が相互変換できることを確認する。

    namespace の区切りは `-`、namespace と Track 名の境界は `--` である
    (draft-ietf-moq-transport-23 §8.8 (Representing Namespace and Track Names))。
    """
    namespace, track_name = msf.parse_name("room-1--video")

    assert namespace == [b"room", b"1"]
    assert track_name == b"video"
    assert msf.serialize_name(namespace, track_name) == "room-1--video"


def test_serialize_name_escapes_a_dot() -> None:
    """リテラルでないバイトを `.` と 16 進 2 桁でエスケープすることを確認する。

    (draft-ietf-moq-transport-23 §8.8 (Representing Namespace and Track Names))
    """
    assert msf.serialize_name([b"room.1"], b"video") == "room.2e1--video"
    assert msf.parse_name("room.2e1--video") == ([b"room.1"], b"video")


def test_parse_name_rejects_a_triple_hyphen() -> None:
    """境界が 2 連続でない入力を拒否することを確認する。

    エラーメッセージには失敗した規則の説明を載せる
    (draft-ietf-moq-transport-23 §8.8 (Representing Namespace and Track Names))。
    """
    with pytest.raises(ValueError, match="invalid Track name: too many separators"):
        msf.parse_name("room---video")


def test_namespace_and_track_name_round_trip() -> None:
    """
    namespace と Track 名を個別に正規表現へ変換し、元へ戻せることを確認する。

    正規表現は DPoP の Authorization Context の `tns` / `tn` が要求する形である
    (draft-ietf-moq-transport-23 §8.8 / draft-nandakumar-moq-generic-dpop-proof-00 §5.1.3)。
    リテラル (`a-z` / `A-Z` / `0-9` / `_`) でないバイトは `.` と 16 進 2 桁になる。
    """
    assert msf.serialize_namespace([b"room-1", b"a.b"]) == "room.2d1-a.2eb"
    assert msf.parse_namespace("room.2d1-a.2eb") == [b"room-1", b"a.b"]

    assert msf.serialize_track_name(b"video-hd.1") == "video.2dhd.2e1"
    assert msf.parse_track_name("video.2dhd.2e1") == b"video-hd.1"


def test_serialize_namespace_of_no_fields_is_empty() -> None:
    """0 フィールドの namespace が空文字列になることを確認する。

    `serialize_name` の `--` と異なり、`tns` は空文字列で 0 フィールドを表す。
    """
    assert msf.serialize_namespace([]) == ""
    assert msf.parse_namespace("") == []


def test_parse_namespace_rejects_an_empty_field() -> None:
    """空のフィールドを持つ namespace を拒否することを確認する。"""
    with pytest.raises(ValueError, match="invalid namespace: namespace field must not be empty"):
        msf.parse_namespace("room--1")


def test_parse_track_name_rejects_a_literal_hyphen() -> None:
    """エスケープされていない `-` を Track 名として拒否することを確認する。

    `-` は namespace の区切りであるため、Track 名では `.2d` へエスケープする。生の
    Track 名を `AuthorizationContext` の `tn` へ渡す取り違えはここで検出できる。
    """
    with pytest.raises(ValueError, match="invalid track name: invalid escape sequence"):
        msf.parse_track_name("video-hd")


def test_parse_track_name_rejects_uppercase_hex() -> None:
    """`.` エスケープの 16 進を大文字で書いた入力を拒否することを確認する。

    §8.8 (Representing Namespace and Track Names) は小文字の 16 進を求める。
    """
    with pytest.raises(
        ValueError, match="invalid track name: hex escape must use lowercase hex digits"
    ):
        msf.parse_track_name("video.2D")
