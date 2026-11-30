# moqt-rs の develop を b4f015e へ更新し、MSF とセッション終了通知の変更へ追随する

- Created: 2026-11-30
- Completed: 2026-11-30
- Branch: feature/update-moqt-rs-b4f015e
- Polished:

## 目的

`Cargo.toml` が追従すると定めている moqt-rs の `develop` ブランチの最新へ `Cargo.lock` を
更新し、moqt-py の Rust バインディング、Python の公開 API、テストを追随させる。差分には
MSF の圧縮 signaling (MSF_COMPRESSION)、CMSF-01 の `cmaf` packaging と SAP type、メディア
PTS の i64 化、peer 起点のセッション終了通知が含まれ、moqt-py が公開している codec と
状態機械のインタフェースに影響する。

## 現状

- `Cargo.lock` は moqt-rs の `85d06562f16` (2026-11-21) を固定している
- 着手時の現行 `develop` の最新は `b4f015ef2d1` (2026-11-30) であり、`85d06562` は現行
  `develop` の祖先である。差は 265 コミットである
- 残りの 2 コミット (`c4def01` / `b4f015e`) はワークスペースのクレート
  (`crates/moq-sub` / `crates/tokio-moq`) だけを変更しており、`shiguredo_moqt` の
  公開 API には影響しない
- 現行の moqt-py は新しい moqt-rs に対して次のコンパイルエラーになる
  - `shiguredo_moqt::msf::TimelineEncodingOptions` が削除され、timeline の encode /
    decode は `MsfCompression` を受け取る `encode_media_timeline` /
    `decode_media_timeline` / `encode_event_timeline` / `decode_event_timeline` に変わった。
    gzip の magic byte による自動判定は廃止され、signal が非圧縮なら gzip 入力を
    展開しない
  - `MsfCatalogDocument::encode` / `decode` も `MsfCompression` を要求する
  - `ObjectProperties::iter` / `len` が削除され、`as_slice` だけになった
  - `SubgroupStreamDecoder::resolved_subgroup_id` がテスト専用 (`pub(crate)`) になった
  - `SessionEvent::RequestOkReceived` に `track_properties` フィールドが追加された
  - `SessionError.reason` が `&'static str` から `Cow<'static, str>` になった
  - `MsfTrack` / `MsfCloneTrack` に `max_grp_sap_starting_type` /
    `max_obj_sap_starting_type` が追加された
- コンパイルは通るが moqt-py 側で追随が必要な差分は次のとおりである
  - `MsfPackaging` に `Catalog` ("catalog") と `Cmaf` ("cmaf") が追加された
    (draft-ietf-moq-msf-02 §5.2.4 / draft-ietf-moq-cmsf-01 §3.5.1)
  - `MsfInitDataKind` に `TrackProperty` ("track-property") と `ObjectProperty`
    ("object-property") が追加された (draft-ietf-moq-msf-02 §5.1.7)
  - `MsfTemplate::start_media_time` / `delta_media_time`、`MsfMediaTimelineEntry::pts_ms`、
    `MsfEventIndex::MediaPtsMs` が i64 になり、負のメディア PTS を扱えるようになった
  - `SessionEvent::PeerClosed` と `Session::recv_session_closed` が追加された。moqt-py は
    transport の `session_closed` が持つ終了コードと理由を状態機械へ渡しておらず、
    peer 起点の終了を `SessionEvent::PeerClosed` として観測できない
  - `RequestOkReceived` が `track_properties` を直接運ぶようになった。moqt-py は受信した
    生バイト列を `decode_track_properties_data` で復号している
  - `TrackProperties::msf_compression` / `ObjectProperties::msf_compression` と
    `track_properties::PROP_MSF_COMPRESSION` (0x78) が追加された
  - `MsfCatalogDocument` / timeline の decode が自動展開をやめたため、Python の
    `MediaTimeline.decode` / `EventTimeline.decode` は圧縮方式を受け取る必要がある
  - moqt-rs に `MsfCatalogTracker`、`msf::log`、`msf::metrics` が追加されたが、これらは
    既存 API の変更ではなく独立した新機能である

## 設計方針

- `cargo update -p shiguredo_moqt` で `Cargo.lock` を `b4f015e` へ更新する
- `ObjectProperties` の走査は `as_slice` を使う
- Subgroup ID が最初の Object ID で決まるモードは、最初に受信した Object の ID を
  moqt-py 側で保持して `subgroup_id` に載せる。2 個目以降の Object で値が変わらないよう、
  ストリームごとのヘッダ情報を更新する
- `RequestOkReceived` は `track_properties` フィールドを使い、生バイト列からの復号をやめる
- `SessionError.reason` は `Cow` のまま受け取り、`CoreSession.close` の理由の固定表を廃止して
  任意の理由文字列を渡せるようにする
- `SessionEvent::PeerClosed` は `peer_closed` イベントとして Python へ公開する。I/O 層は
  `peer_closed` で transport を閉じない (`CloseSession` の `close` と区別する)。
  `ClientTransport` / `ServerTransport` の `session_closed` コールバックに終了コードと理由を
  追加し、`Runtime.receive_session_closed` から `CoreSession.recv_session_closed` を呼ぶ
- transport 由来の終了コードを既知コードとして扱うための
  `normalize_session_termination_code` を Python へ公開する
- MSF の encode / decode は `compression` 引数 (0 = 非圧縮、1 = gzip) を受け取り、
  `MsfCompression` へ変換する。`msf.COMPRESSION_NONE` / `msf.COMPRESSION_GZIP` を公開し、
  `Catalog` / `DeltaUpdate` / `MediaTimeline` / `EventTimeline` の encode / decode と
  `Catalog.apply_delta` に揃える。gzip の自動判定は行わない
- `TrackProperties` / `ObjectProperties` に `msf_compression` アクセサと
  `PROP_MSF_COMPRESSION` 定数を追加する
- `Template` / `MediaTimeline` / `EventTimeline` のメディア時刻は i64 にする
- `Track` / `CloneTrack` に SAP type の 2 フィールドを、`InitData` に種別を追加する。
  packaging の `catalog` / `cmaf` を扱えるようにする
- `MsfCatalogTracker` と `msf::log` / `msf::metrics` は既存 API の追随ではない独立した
  新機能であるため、本 issue では公開しない
- 生成物である `python/moqt/_native.pyi` を再生成し、差分を確認する

## 完了条件

- `cargo update -p shiguredo_moqt` 後の `Cargo.lock` で `uv run pytest` が全件通ること
- `cargo fmt` / `cargo clippy --all-targets --all-features -- -D warnings` / `cargo test` /
  `ruff` / `ty` / `prek run --all-files` が通ること
- 次の振る舞いを Python 境界のテストで固定すること
  - `compression` を指定したカタログ・メディアタイムライン・イベントタイムラインの往復と、
    非圧縮として渡した gzip 入力の拒否
  - 負のメディア PTS の往復と、i64 の範囲を超える値の拒否
  - SAP type フィールド、init data の種別、`catalog` / `cmaf` packaging の往復
  - `recv_session_closed` が `peer_closed` イベントを発行し、セッションが `closed` に
    なること
  - `RequestOkReceived` の `track_properties` がイベントに載ること
- `python/moqt/_native.pyi` がビルドから再生成した内容と一致すること

## 解決方法

`cargo update -p shiguredo_moqt` で `Cargo.lock` の `shiguredo_moqt` を `85d06562` から
`b4f015ef` へ更新した。moqt-py 側は次のとおり追随させた。

- `ObjectProperties` の走査を `as_slice` に変え、`RequestOkReceived` が運ぶ
  `track_properties` を使って生バイト列からの復号をやめた
- Subgroup ID を最初の Object ID で決めるモードで、最初の Object の ID をヘッダ情報へ
  記録し、2 個目以降の Object にも同じ値を載せるようにした
- `SessionEvent::PeerClosed` を `peer_closed` イベントとして公開した。I/O 層の
  `session_closed` コールバックに終了コードと理由を追加し、
  `Runtime.receive_session_closed` から `CoreSession.recv_session_closed` を呼ぶ。
  `CloseSession` の `close` では従来どおり transport を閉じ、`peer_closed` では
  閉じ直さない
- `CoreSession.close` の理由の固定表を廃止し、任意の理由文字列を渡せるようにした
- `normalize_session_termination_code` を公開した
- MSF のカタログ・タイムラインの encode / decode に `compression` 引数 (0 = 非圧縮、
  1 = gzip) を追加し、gzip の magic byte による自動判定をやめた。`COMPRESSION_NONE` /
  `COMPRESSION_GZIP`、`PROP_MSF_COMPRESSION`、`TrackProperties.msf_compression` /
  `ObjectProperties.msf_compression` を追加した
- メディア PTS を i64 にし、`Track` / `CloneTrack` の SAP type、`InitData` の種別、
  `catalog` / `cmaf` packaging を扱えるようにした
- 生成物の `python/moqt/_native.pyi` を再生成した
- LOC の対応仕様表記を draft-05 に揃えた

`MsfCatalogTracker`、`msf::log`、`msf::metrics` は既存 API の追随ではない独立した
新機能であるため、今回の対応には含めていない。

### 確認

`uv run pytest` は 680 件すべて通る (TEST_MOQT_URI が要る 13 件は skip)。
`cargo fmt` / `cargo clippy --all-targets --all-features -- -D warnings` / `cargo test` /
`ruff` / `ty` / `prek run --all-files` (pre-commit ステージと pre-push ステージ) も通る。
`python/moqt/_native.pyi` は再生成しても差分が出ないことを確認した。
