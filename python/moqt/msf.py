"""MSF (MOQT Streaming Format) のカタログとタイムライン。

draft-ietf-moq-msf-02 のカタログ・メディアタイムライン・イベントタイムライン・
URI を扱う。いずれも JSON 文書であり、Rust 側が draft の MUST に照らした検証と
delta 更新の適用を担う。

カタログは ``catalog`` という Track 名で配信する (draft-ietf-moq-msf-02 §5 (Catalog))。
``CATALOG_TRACK_NAME`` がその名前である。

カタログと delta 更新は JSON 文字列を経由せずに組み立てられる。``Track`` /
``CloneTrack`` / ``RemoveTrack`` が操作の対象であり、``Catalog.add_track`` と
``DeltaUpdate`` の各メソッドがそれらを取り込む。追加した内容が draft の MUST に
違反する場合は encode 時に ``ValueError`` になる。

``cmaf`` のトラックで配信する可能性があるイベントは、``Track.emsg`` や
``CloneTrack.emsg`` に ``Emsg`` のリストで指定する (draft-ietf-moq-cmsf-02 §3.7.5.1)。

Content Protection (draft-ietf-moq-cmsf-02 §5.2) の DRM 記述は ``ContentProtection`` /
``DrmSystem`` / ``DrmUrl`` で組み立て、``Catalog.add_content_protection`` で root へ
登録する。トラックは ``content_protection_ref_ids`` でその ``ref_id`` を参照する。

Track 識別子 (``namespace--track``) と、その構成要素である namespace と Track 名の
正規表現 (draft-ietf-moq-transport-23 §8.8) の相互変換も扱う。``parse_name`` /
``serialize_name`` が識別子全体、``parse_namespace`` / ``serialize_namespace`` と
``parse_track_name`` / ``serialize_track_name`` が構成要素である。``moqt.c4m`` の
``AuthorizationContext`` が要求する ``tns`` / ``tn`` は後者の表現である。

カタログとタイムラインの encode / decode は ``compression`` 引数を取る。値は
MSF_COMPRESSION property の値であり、``COMPRESSION_NONE`` (0) または
``COMPRESSION_GZIP`` (1) を渡す。gzip の magic byte による自動判定は行わない
(draft-ietf-moq-msf-02 §12.1.1 (Compression Signaling))。

MSF は draft 由来であり、将来の改訂で変更される可能性がある。
"""

from moqt import _native
from moqt._native import (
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
    parse_fragment_pairs,
    parse_msf_fragment,
    parse_name,
    parse_namespace,
    parse_track_name,
    resolve_catalog_variables,
    resolve_timeline_template,
    serialize_name,
    serialize_namespace,
    serialize_track_name,
)

MSF_VERSION: str = _native.MSF_VERSION
"""このライブラリが対応する MSF のバージョン (draft-ietf-moq-msf-02 §5.1.1)。"""

CMSF_CLEARKEY_SYSTEM_ID: str = _native.CMSF_CLEARKEY_SYSTEM_ID
"""カタログの ``DrmSystem.system_id`` に指定する ClearKey の ID (draft-ietf-moq-cmsf-02 §5.4)。"""

CMSF_COMMON_SYSTEM_ID: str = _native.CMSF_COMMON_SYSTEM_ID
"""ClearKey で使う共通形式の PSSH box のシステム ID (draft-ietf-moq-cmsf-02 §5.4)。"""

CMSF_FAIRPLAY_SYSTEM_ID: str = _native.CMSF_FAIRPLAY_SYSTEM_ID
"""FairPlay Streaming の DRM システム ID (draft-ietf-moq-cmsf-02 Table 12)。
この ID の Content Protection エントリは ``cert_url`` が必須である (同 §5.2.1.4.3)。"""

CATALOG_TRACK_NAME: bytes = _native.MSF_CATALOG_TRACK_NAME
"""カタログを配信する Track 名 (draft-ietf-moq-msf-02 §5 (Catalog))。"""

COMPRESSION_NONE: int = _native.COMPRESSION_NONE
"""MSF_COMPRESSION の値 0。payload は非圧縮である
(draft-ietf-moq-msf-02 §12.1.2 (MSF Compression Values))。"""

COMPRESSION_GZIP: int = _native.COMPRESSION_GZIP
"""MSF_COMPRESSION の値 1。payload は gzip (RFC 1952) で圧縮されている
(draft-ietf-moq-msf-02 §12.1.2 (MSF Compression Values))。"""

__all__ = [
    "CATALOG_TRACK_NAME",
    "CMSF_CLEARKEY_SYSTEM_ID",
    "CMSF_COMMON_SYSTEM_ID",
    "CMSF_FAIRPLAY_SYSTEM_ID",
    "COMPRESSION_GZIP",
    "COMPRESSION_NONE",
    "MSF_VERSION",
    "Accessibility",
    "AuthInfo",
    "Buffers",
    "Catalog",
    "CloneTrack",
    "ContentProtection",
    "DeltaUpdate",
    "DrmSystem",
    "DrmUrl",
    "Emsg",
    "EventTimeline",
    "InitData",
    "MediaTimeline",
    "RemoveTrack",
    "Template",
    "Track",
    "Uri",
    "parse_fragment_pairs",
    "parse_msf_fragment",
    "parse_name",
    "parse_namespace",
    "parse_track_name",
    "resolve_catalog_variables",
    "resolve_timeline_template",
    "serialize_name",
    "serialize_namespace",
    "serialize_track_name",
]
