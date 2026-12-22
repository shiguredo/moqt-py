//! WebTransport の I/O と MOQT の状態機械を接続する facade。
//!
//! I/O は Python の webtransport-py が担当し、このモジュールは MOQT の Sans I/O
//! セッション状態機械を Python から駆動する facade を公開する。
//!
//! # 役割分担
//!
//! - Python 側: ストリームの開設・送信・終了、datagram の送受信、イベントループ
//! - Rust 側: メッセージと data stream のデコード、プロトコル状態機械の駆動
//!
//! Python 側は peer から届いたストリームの種別 (制御・request・data) を判定して
//! 対応する `receive_*` を呼ぶ。Rust 側は自側が送るべきバイト列をイベントとして
//! 返し、ストリームの実体には触れない。
//!
//! `moqt.moqt` が公開する `Session` と `Event` はこのモジュールの [`CoreSession`] と
//! [`CoreEvent`] である。

use std::collections::{HashMap, HashSet};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};

use crate::errors::{codec_error, runtime_error};
use crate::message_parameters::LocationFilter;
use shiguredo_moqt::decoder::MessageDecoder;
use shiguredo_moqt::error::MessageError;
use shiguredo_moqt::message::common::{Location, TrackNamespace};
use shiguredo_moqt::message::{
    ControlMessage, ErrorDetail, ErrorDetails, Namespace, NamespaceDone, Publish, PublishDone,
    PublishNamespace, PublishSkipped, PublishStateNotify, Redirect, RequestError, RequestOk,
    RequestUpdate, Subscribe, SubscribeNamespace, SubscribeOk, SubscribeTracks, TrackStatus,
};
use shiguredo_moqt::message_parameter::{
    AuthorizationToken, LocationFilter as MoqtLocationFilter, MessageParameter,
    MessageParameterValue, MessageParameters, PARAM_AUTHORIZATION_TOKEN, PARAM_FILL_PARAMETERS,
    PARAM_GROUP_ORDER, PARAM_INCLUDE_PROPERTIES, PARAM_LARGEST_OBJECT, PARAM_LOCATION_FILTER,
    PARAM_OBJECT_PROPERTY_FILTER, PARAM_OBJECTID_FILTER, PARAM_PAUSED, PARAM_PRIORITY_FILTER,
    PARAM_SUBGROUP_FILTER, PARAM_SUBSCRIBER_PRIORITY, PARAM_TRACK_NAMESPACE_PREFIX,
    PARAM_TRACK_PROPERTY_FILTER,
};
use shiguredo_moqt::parameter::DEFAULT_MAX_CONTROL_MESSAGE_SIZE;
use shiguredo_moqt::parameter::{
    SETUP_OPTION_AUTHORIZATION_TOKEN, SETUP_OPTION_MOQT_IMPLEMENTATION, SetupOption,
    SetupOptionValue, SetupOptions,
};
use shiguredo_moqt::session::core::Session;
use shiguredo_moqt::session::types::{
    DEFAULT_PUBLISHER_GROUP_ORDER_ASCENDING, DataStreamId, DatagramAcceptance, Fetch, FetchState,
    RequestKind, RequestStreamEnd, ResetTracking, SessionEvent, SessionState, Subscription,
    SubscriptionInitiator, SubscriptionState, TerminationReason, TrackDataAcceptance, TrackRole,
    TrackStatusEntry, TrackStatusResponse, Transport,
};
use shiguredo_moqt::stream::DataStreamType;
use shiguredo_moqt::stream::datagram::ObjectDatagram;
use shiguredo_moqt::stream::decoder::{
    DecodedFetchEntry, DecodedSubgroupObject, FetchStreamDecoder, SubgroupStreamDecoder,
};
use shiguredo_moqt::stream::fetch::FetchHeader;
use shiguredo_moqt::stream::subgroup::{SubgroupHeader, SubgroupIdMode};
use shiguredo_moqt::track_properties::{TrackProperties, TrackProperty, TrackPropertyValue};
use shiguredo_moqt::varint;

/// ストリーム 1 本あたりに保持する未完成データの上限。
///
/// 制御メッセージの本文は u16 長、サブグループのヘッダとオブジェクトは vi64 長で
/// 表現される。完成したメッセージだけを状態機械へ渡す限りこの上限には達しないため、
/// 上限を超えるのは peer が壊れたストリームを送り続けている場合に限られる。
const MAX_STREAM_BUFFER_BYTES: usize = 128 * 1024;

/// 購読が確定していないために保留するデータストリームの本数の上限。
///
/// 保留するのは、状態機械が Track Alias を購読へ紐づけられるようになるまでの間だけ
/// である。上限に達するのは、購読が成立しないまま未知の Track Alias のストリームが
/// 届き続けている場合だけである。上限を超えたら保留をすべて捨て、以後のデータは
/// 状態機械へ渡さない。ストリームごとの保持バイト列は `MAX_STREAM_BUFFER_BYTES` が
/// 制限する。
const MAX_PENDING_DATA_STREAMS: usize = 256;

// Subgroup ID のエンコードモード (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))
//
// SUBGROUP_ID_MODE は Type Flags の bits 1-2 (mask 0x06) の 2 bit である。Python からは
// 数値ではなく名前で指定させるため、モード名の文字列として公開する。0b11 は将来の
// ために予約されている。draft 由来であり、将来の改訂で変更される可能性がある。
/// Subgroup ID を 0 に固定するモード (SUBGROUP_ID_MODE = 0b00)
pub(crate) const SUBGROUP_ID_MODE_ZERO: &str = "zero";
/// 最初の Object ID を Subgroup ID にするモード (SUBGROUP_ID_MODE = 0b01)
pub(crate) const SUBGROUP_ID_MODE_FIRST_OBJECT_ID: &str = "first_object_id";
/// Subgroup ID フィールドを送るモード (SUBGROUP_ID_MODE = 0b10)
pub(crate) const SUBGROUP_ID_MODE_EXPLICIT: &str = "explicit";

/// `buf` の先頭から vi64 をデコードし `(値, 消費バイト数)` を返す。
///
/// バイト列が途中で切れている場合は `None` を返し、続きの到着を待つ。
pub(crate) fn decode_varint_prefix(buf: &[u8]) -> Result<Option<(u64, usize)>, MessageError> {
    match varint::decode(buf) {
        Ok((value, consumed)) => Ok(Some((value, consumed))),
        Err(MessageError::UnexpectedEof) => Ok(None),
        Err(error) => Err(error),
    }
}

/// `buf` の先頭にある制御メッセージの全長を返す。
///
/// 制御メッセージは Type (vi64) + Length (u16 big-endian) + Message Body で構成される
/// (draft-ietf-moq-transport-23 §9 (Control Messages))。長さを決めるヘッダが
/// 途中で切れている場合は `None` を返し、続きの到着を待つ。
pub(crate) fn control_message_length(buf: &[u8]) -> Result<Option<usize>, MessageError> {
    let Some((_, type_len)) = decode_varint_prefix(buf)? else {
        return Ok(None);
    };
    // draft-23 では Length も vi64 である
    // (draft-ietf-moq-transport-23 §9 (Control Messages) / §8.1 (Variable-Length Integers))。
    let Some((body_len, length_len)) = decode_varint_prefix(&buf[type_len..])? else {
        return Ok(None);
    };
    let body_len = usize::try_from(body_len).map_err(|_| MessageError::PayloadTooLong)?;
    Ok(Some(type_len + length_len + body_len))
}

/// `buf` の先頭から完成した制御メッセージを 1 件デコードし `(メッセージ, 消費バイト数)` を返す。
///
/// 本文全体が揃っている場合だけ `ControlMessage::decode` へ渡す。揃っていない場合は
/// `None` を返し、続きの到着を待つ。
pub(crate) fn decode_control_message(
    buf: &[u8],
) -> Result<Option<(ControlMessage, usize)>, MessageError> {
    match control_message_length(buf)? {
        Some(length) if buf.len() >= length => {
            let (message, consumed) = ControlMessage::decode(buf)?;
            Ok(Some((message, consumed)))
        }
        _ => Ok(None),
    }
}

/// ストリーム ID ごとの受信バッファ。
///
/// WebTransport の受信 fragment 境界はメッセージ境界と一致しないため、完成した
/// メッセージだけを取り出せるまでバイト列を蓄積する。
#[derive(Default)]
struct StreamBuffers {
    buffers: HashMap<u64, Vec<u8>>,
}

impl StreamBuffers {
    /// 断片を追加し、上限を超える場合はエラーを返す。
    fn push(&mut self, stream_id: u64, data: &[u8]) -> PyResult<()> {
        let buffer = self.buffers.entry(stream_id).or_default();
        let next_len = buffer
            .len()
            .checked_add(data.len())
            .ok_or_else(|| PyValueError::new_err("stream buffer length overflow"))?;
        if next_len > MAX_STREAM_BUFFER_BYTES {
            return Err(PyValueError::new_err(format!(
                "stream buffer is too large: expected at most {MAX_STREAM_BUFFER_BYTES} bytes, got {next_len} bytes for stream {stream_id}"
            )));
        }
        buffer.extend_from_slice(data);
        Ok(())
    }

    /// 断片を追加しても上限を超えないかを返す。
    ///
    /// 上限を超えるストリームは購読と無関係であるため、例外ではなく破棄で扱う。
    fn fits(&self, stream_id: u64, data: &[u8]) -> bool {
        let current = self.buffers.get(&stream_id).map_or(0, Vec::len);
        current.saturating_add(data.len()) <= MAX_STREAM_BUFFER_BYTES
    }

    /// バッファへの参照を返す。
    fn get(&self, stream_id: u64) -> &[u8] {
        self.buffers.get(&stream_id).map_or(&[], Vec::as_slice)
    }

    /// デコード済みのバイト列をバッファの先頭から取り除く。
    fn consume(&mut self, stream_id: u64, consumed: usize) {
        if let Some(buffer) = self.buffers.get_mut(&stream_id) {
            buffer.drain(..consumed);
        }
    }

    /// バッファを破棄する。
    fn remove(&mut self, stream_id: u64) {
        self.buffers.remove(&stream_id);
    }
}

/// Python 側から渡された Track Namespace をライブラリの型へ変換する。
pub(crate) fn track_namespace_from_python(fields: Vec<Vec<u8>>) -> PyResult<TrackNamespace> {
    TrackNamespace::new(fields).map_err(|error| PyValueError::new_err(error.to_string()))
}

/// Python 側から渡された reason phrase をライブラリの型へ変換する。
fn reason_from_python(reason: &str) -> PyResult<shiguredo_moqt::message::ReasonPhrase> {
    shiguredo_moqt::message::ReasonPhrase::new(reason)
        .map_err(|error| PyValueError::new_err(error.to_string()))
}

/// 値が長さ付きバイト列であるパラメータ型かを返す。
///
/// これらの型の値は先頭の vi64 が値本体の長さである
/// (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))。
/// LOCATION_FILTER は Location Filter Type が後続フィールドを定める Type-prefixed であり、
/// ここには含めない (draft-ietf-moq-transport-23 §9.19.9 (LOCATION FILTER Parameter))。
fn is_length_prefixed(param_type: u64) -> bool {
    matches!(
        param_type,
        PARAM_AUTHORIZATION_TOKEN
            | PARAM_SUBGROUP_FILTER
            | PARAM_OBJECTID_FILTER
            | PARAM_PRIORITY_FILTER
            | PARAM_OBJECT_PROPERTY_FILTER
            | PARAM_TRACK_PROPERTY_FILTER
    )
}

/// 長さ付きバイト列のパラメータの値がエンコード済みであることを検証する。
///
/// フィルタ本体 (Range Filter の `SetID | Start Delta | End Delta`) のような
/// 長さプレフィックスを持たないバイト列を渡された場合に、黙って別の値として
/// 解釈しないよう長さを照合する。LOCATION_FILTER は値そのものが 1 つのフィルタで
/// あり、値域全体がフィルタとして解釈できなければならない。
fn validate_encoded_value(param_type: u64, value: &[u8]) -> PyResult<()> {
    if param_type == PARAM_LOCATION_FILTER {
        // Type が必須フィールド数を定めるため、余剰バイトはエラーになる
        MoqtLocationFilter::decode(value).map_err(codec_error)?;
        return Ok(());
    }
    if !is_length_prefixed(param_type) {
        return Ok(());
    }
    let Some((declared, prefix_len)) = decode_varint_prefix(value).map_err(codec_error)? else {
        return Err(PyValueError::new_err(format!(
            "message parameter {param_type:#x} requires an encoded value with a length prefix, got {} bytes; build the value with encode_varint(len(body)) + body",
            value.len()
        )));
    };
    let remaining = (value.len() - prefix_len) as u64;
    if declared != remaining {
        return Err(PyValueError::new_err(format!(
            "message parameter {param_type:#x} requires an encoded value: the length prefix declares {declared} bytes but {remaining} bytes follow"
        )));
    }
    Ok(())
}

/// Python 側の値 1 件をパラメータへ変換する。
///
/// `Event.parameters` / `Message.parameters` / `MessageParameters.to_dict()` が返す
/// 「型番号をキーにしたエンコード済みバイト列の辞書」の値と同じ形式を第一に受け付ける。
/// `bytes` は長さ付きバイト列の型では長さプレフィックスを含むエンコード済みの値として
/// 解釈し、宣言長と実際の長さが一致しない場合は `ValueError` にする。
///
/// `bytes` 以外は型ごとの Python 表現として解釈する。`uint8` と `vi64` は `int`、
/// `LARGEST_OBJECT` は `(group_id, object_id)`、`TRACK_NAMESPACE_PREFIX` は `bytes` の
/// リスト、`FILL_PARAMETERS` は入れ子の辞書、`AUTHORIZATION_TOKEN` は `{"kind": ...}`
/// の辞書または `(token_type, token_value)` のタプル、`LOCATION_FILTER` は
/// `LocationFilter` である。
pub(crate) fn parameter_from_python(
    param_type: u64,
    value: &Bound<'_, PyAny>,
) -> PyResult<MessageParameter> {
    // LOCATION_FILTER の型付き表現はバイト列より先に受け付ける
    if param_type == PARAM_LOCATION_FILTER
        && let Ok(filter) = value.cast::<LocationFilter>()
    {
        return Ok(MessageParameter {
            param_type,
            value: MessageParameterValue::LocationFilter(filter.borrow().inner()),
        });
    }
    // FILL_PARAMETERS は外側の長さを持たず、内側のパラメータ数が終端を定める
    // (draft-ietf-moq-transport-23 §9.19.15 (FILL PARAMETERS Parameter))。
    // 受信側が返すエンコード済みバイト列はパラメータブロックとしてデコードする
    if param_type == PARAM_FILL_PARAMETERS
        && let Ok(encoded) = value.cast::<PyBytes>()
    {
        let (parameters, _) = MessageParameters::decode(encoded.as_bytes()).map_err(codec_error)?;
        return Ok(MessageParameter {
            param_type,
            value: MessageParameterValue::FillParameters(parameters),
        });
    }
    // エンコード済みバイト列 (受信側が返す辞書の値と同じ形式) として解釈する
    if let Ok(encoded) = value.cast::<PyBytes>() {
        validate_encoded_value(param_type, encoded.as_bytes())?;
        return decode_parameter_entry(param_type, encoded.as_bytes());
    }
    Ok(MessageParameter {
        param_type,
        value: typed_parameter_value_from_python(param_type, value)?,
    })
}

/// パラメータ型に応じて Python 側の型付きの値をライブラリの型へ変換する。
fn typed_parameter_value_from_python(
    param_type: u64,
    value: &Bound<'_, PyAny>,
) -> PyResult<MessageParameterValue> {
    match param_type {
        // uint8 で表現するパラメータ (draft-ietf-moq-transport-23 §9.19)
        PARAM_PAUSED | PARAM_SUBSCRIBER_PRIORITY | PARAM_GROUP_ORDER | PARAM_INCLUDE_PROPERTIES => {
            Ok(MessageParameterValue::Uint8(value.extract::<u8>()?))
        }
        // 長さ付きバイト列で表現するフィルタは、エンコード済みバイト列だけを受け付ける。
        // エンコード済みバイト列は呼び出し元の `parameter_from_python` が処理済みである
        PARAM_SUBGROUP_FILTER
        | PARAM_OBJECTID_FILTER
        | PARAM_PRIORITY_FILTER
        | PARAM_OBJECT_PROPERTY_FILTER
        | PARAM_TRACK_PROPERTY_FILTER => Err(PyValueError::new_err(format!(
            "message parameter {param_type:#x} requires an encoded value with a length prefix, got {}",
            value.get_type().name()?
        ))),
        // LOCATION_FILTER は Type-prefixed であり、`LocationFilter` かエンコード済みの
        // フィルタ本体だけを受け付ける。どちらも `parameter_from_python` が処理済みである
        PARAM_LOCATION_FILTER => Err(PyValueError::new_err(format!(
            "message parameter {param_type:#x} requires a LocationFilter or encoded filter bytes, got {}",
            value.get_type().name()?
        ))),
        // Track Namespace で表現するパラメータ
        PARAM_TRACK_NAMESPACE_PREFIX => Ok(MessageParameterValue::TrackNamespacePrefix(
            track_namespace_from_python(value.extract::<Vec<Vec<u8>>>()?)?,
        )),
        // Location (Group ID + Object ID) で表現するパラメータ
        PARAM_LARGEST_OBJECT => {
            let (group, object) = value.extract::<(u64, u64)>()?;
            Ok(MessageParameterValue::Location { group, object })
        }
        // AUTHORIZATION_TOKEN は 4 種の Token 構造を取る
        // (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
        // SETUP と同じ表現で受け取る
        PARAM_AUTHORIZATION_TOKEN => Ok(MessageParameterValue::AuthorizationToken(
            authorization_token_from_python(value)?,
        )),
        // FILL_PARAMETERS の内側パラメータ群 (draft-ietf-moq-transport-23 §9.19.15 (FILL PARAMETERS Parameter))
        PARAM_FILL_PARAMETERS => Ok(MessageParameterValue::FillParameters(
            message_parameters_from_python(value)?,
        )),
        // それ以外は vi64 として扱う
        _ => Ok(MessageParameterValue::VarInt(value.extract::<u64>()?)),
    }
}

/// Python 側の辞書から `MessageParameters` を構築する。
///
/// キーはパラメータ型、値は `Event.parameters` / `Message.parameters` /
/// `MessageParameters.to_dict()` と同じ「パラメータ 1 件分のエンコード済みバイト列」、
/// または型ごとの Python 表現である。AUTHORIZATION_TOKEN は複数回指定できるため、
/// 値にリストを渡した場合は同じ型を複数回追加する。
pub(crate) fn message_parameters_from_python(
    value: &Bound<'_, PyAny>,
) -> PyResult<MessageParameters> {
    let dict = value.cast::<PyDict>()?;
    let mut parameters = MessageParameters::new();
    for (key, item) in dict.iter() {
        let param_type = key.extract::<u64>()?;

        if param_type == PARAM_AUTHORIZATION_TOKEN
            && let Ok(tokens) = item.cast::<PyList>()
        {
            for token in tokens.iter() {
                parameters.push(parameter_from_python(param_type, &token)?);
            }
            continue;
        }

        parameters.push(parameter_from_python(param_type, &item)?);
    }
    // 値域 (PAUSED の 0/1、uint8) と重複を構築時に検証する。encode は
    // ライブラリの検証をそのまま使う
    // (draft-ietf-moq-transport-23 §9.19 (Control Message Parameters))。
    parameters.encode(&mut Vec::new()).map_err(codec_error)?;
    Ok(parameters)
}

/// `MessageParameters` を Python 側の辞書へ変換する。
///
/// 値はパラメータ 1 件分のエンコード済みバイト列である。Python 側で解釈する
/// 場合は `_decode_parameter` を使う。
pub(crate) fn message_parameters_to_python(
    py: Python<'_>,
    parameters: &MessageParameters,
) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    for parameter in parameters.as_slice() {
        let value = PyBytes::new(py, &encode_parameter_value(parameter)?).into_any();
        // AUTHORIZATION_TOKEN は複数回出現できるためリストで保持する
        if parameter.param_type == PARAM_AUTHORIZATION_TOKEN {
            match dict.get_item(parameter.param_type)? {
                Some(existing) => existing.cast::<PyList>()?.append(value)?,
                None => {
                    let list = PyList::empty(py);
                    list.append(value)?;
                    dict.set_item(parameter.param_type, list)?;
                }
            }
            continue;
        }
        dict.set_item(parameter.param_type, value)?;
    }
    Ok(dict.unbind())
}

/// パラメータ 1 件を値部分だけのバイト列へエンコードする。
///
/// `MessageParameterValue` のエンコード関数は公開されていないため、
/// パラメータ 1 件だけのリストを encode / decode して取り出す。
fn encode_parameter_value(parameter: &MessageParameter) -> PyResult<Vec<u8>> {
    let mut parameters = MessageParameters::new();
    parameters.push(parameter.clone());
    let mut buf = Vec::new();
    parameters.encode(&mut buf).map_err(codec_error)?;
    // 先頭はパラメータ数 (vi64)、続いて KVP の delta key (vi64) である。
    // パラメータ 1 件だけのリストでは delta key は 0 になる
    let mut offset = 0;
    for _ in 0..2 {
        let (_, consumed) = varint::decode(&buf[offset..]).map_err(codec_error)?;
        offset += consumed;
    }
    Ok(buf[offset..].to_vec())
}

/// Python 側の辞書から `TrackProperties` を構築する。
fn track_properties_from_python(value: &Bound<'_, PyAny>) -> PyResult<TrackProperties> {
    let dict = value.cast::<PyDict>()?;
    let mut properties = TrackProperties::new();
    for (key, item) in dict.iter() {
        let prop_type = key.extract::<u64>()?;
        // 偶数型は varint、奇数型は長さ付きバイト列で表現する
        let prop_value = if prop_type % 2 == 1 {
            TrackPropertyValue::Bytes(item.extract::<Vec<u8>>()?)
        } else {
            TrackPropertyValue::VarInt(item.extract::<u64>()?)
        };
        properties.push(TrackProperty {
            prop_type,
            value: prop_value,
        });
    }
    Ok(properties)
}

/// `TrackProperties` を Python 側の辞書へ変換する。
fn track_properties_to_python(
    py: Python<'_>,
    properties: &TrackProperties,
) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    for property in properties.as_slice() {
        match &property.value {
            TrackPropertyValue::VarInt(value) => dict.set_item(property.prop_type, *value)?,
            TrackPropertyValue::Bytes(value) => {
                dict.set_item(property.prop_type, PyBytes::new(py, value))?
            }
        }
    }
    Ok(dict.unbind())
}

/// Track Namespace を Python 側のフィールド列へ変換する。
pub(crate) fn track_namespace_to_python(
    py: Python<'_>,
    namespace: &TrackNamespace,
) -> PyResult<Py<PyList>> {
    let fields = PyList::empty(py);
    for field in namespace.fields() {
        fields.append(PyBytes::new(py, field))?;
    }
    Ok(fields.unbind())
}

/// パラメータ 1 件分のエンコード済みバイト列をデコードする。
///
/// `value` はパラメータの値部分だけのバイト列である。型と値形式の対応は
/// パラメータ型ごとに決まっているため、型を付けた 1 件のリストとしてデコードする。
/// (draft-ietf-moq-transport-23 §9.19 (Control Message Parameters))
pub(crate) fn decode_parameter_entry(param_type: u64, value: &[u8]) -> PyResult<MessageParameter> {
    // パラメータ 1 件だけのリストを組み立てる。KVP の型は直前の型との差分であり、
    // 先頭の直前の型は 0 である (draft-ietf-moq-transport-23 §8.3 (Key-Value-Pair Structure))
    let mut buf = Vec::new();
    varint::encode(1, &mut buf);
    varint::encode(param_type, &mut buf);
    buf.extend_from_slice(value);
    let (parameters, _consumed) = MessageParameters::decode(&buf).map_err(codec_error)?;
    parameters
        .as_slice()
        .first()
        .cloned()
        .ok_or_else(|| PyValueError::new_err("parameter could not be decoded"))
}

/// パラメータ 1 件を Python 側の値へ変換する。
///
/// `value` はパラメータの値部分だけのバイト列である。
pub(crate) fn decode_parameter_to_python(
    py: Python<'_>,
    param_type: u64,
    value: &[u8],
) -> PyResult<Py<PyAny>> {
    let parameter = decode_parameter_entry(param_type, value)?;
    parameter_value_to_python(py, &parameter.value)
}

/// パラメータ値の表現を Python 側の値へ変換する。
///
/// `MessageParameterValue` をそのまま解釈した結果を返す。アプリは
/// `Event.parameters` の生バイトをこの関数で解釈する。
///
/// AUTHORIZATION_TOKEN は `kind` で種別を表す辞書になり、キーは種別ごとに異なる
/// (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
/// LOCATION_FILTER は `LocationFilter` になる。
pub(crate) fn parameter_value_to_python(
    py: Python<'_>,
    value: &MessageParameterValue,
) -> PyResult<Py<PyAny>> {
    match value {
        MessageParameterValue::VarInt(value) => Ok(value.into_pyobject(py)?.into_any().unbind()),
        MessageParameterValue::Uint8(value) => Ok(value.into_pyobject(py)?.into_any().unbind()),
        MessageParameterValue::LengthPrefixed(value) => {
            Ok(PyBytes::new(py, value).into_any().unbind())
        }
        MessageParameterValue::Location { group, object } => {
            Ok((*group, *object).into_pyobject(py)?.into_any().unbind())
        }
        MessageParameterValue::TrackNamespacePrefix(namespace) => {
            Ok(track_namespace_to_python(py, namespace)?.into_any())
        }
        MessageParameterValue::AuthorizationToken(token) => {
            let dict = PyDict::new(py);
            // 種別ごとに必要なキーだけを入れる。`alias` は DELETE / REGISTER / USE_ALIAS、
            // `token_type` と `token_value` は REGISTER / USE_VALUE が持つ
            // (draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression))。
            match token {
                AuthorizationToken::Delete { alias } => {
                    dict.set_item("kind", "delete")?;
                    dict.set_item("alias", *alias)?;
                }
                AuthorizationToken::Register {
                    alias,
                    token_type,
                    token_value,
                } => {
                    dict.set_item("kind", "register")?;
                    dict.set_item("alias", *alias)?;
                    dict.set_item("token_type", *token_type)?;
                    dict.set_item("token_value", PyBytes::new(py, token_value))?;
                }
                AuthorizationToken::UseAlias { alias } => {
                    dict.set_item("kind", "use_alias")?;
                    dict.set_item("alias", *alias)?;
                }
                AuthorizationToken::UseValue {
                    token_type,
                    token_value,
                } => {
                    dict.set_item("kind", "use_value")?;
                    dict.set_item("token_type", *token_type)?;
                    dict.set_item("token_value", PyBytes::new(py, token_value))?;
                }
            }
            Ok(dict.into_any().unbind())
        }
        MessageParameterValue::LocationFilter(filter) => {
            Ok(Py::new(py, LocationFilter::wrap(*filter))?.into_any())
        }
        MessageParameterValue::FillParameters(parameters) => {
            Ok(message_parameters_to_python(py, parameters)?.into_any())
        }
    }
}

/// メッセージ種別を表す文字列を返す。
pub(crate) fn message_kind(message: &ControlMessage) -> &'static str {
    match message {
        ControlMessage::Setup(_) => "setup",
        ControlMessage::Goaway(_) => "goaway",
        ControlMessage::RequestOk(_) => "request_ok",
        ControlMessage::RequestError(_) => "request_error",
        ControlMessage::Subscribe(_) => "subscribe",
        ControlMessage::SubscribeOk(_) => "subscribe_ok",
        ControlMessage::RequestUpdate(_) => "request_update",
        ControlMessage::Publish(_) => "publish",
        ControlMessage::PublishDone(_) => "publish_done",
        ControlMessage::PublishStateNotify(_) => "publish_state_notify",
        ControlMessage::Fetch(_) => "fetch",
        ControlMessage::TrackStatus(_) => "track_status",
        ControlMessage::PublishNamespace(_) => "publish_namespace",
        ControlMessage::SubscribeNamespace(_) => "subscribe_namespace",
        ControlMessage::SubscribeTracks(_) => "subscribe_tracks",
        ControlMessage::Namespace(_) => "namespace",
        ControlMessage::NamespaceDone(_) => "namespace_done",
        ControlMessage::PublishSkipped(_) => "publish_skipped",
    }
}

/// メッセージが運ぶ Request ID を返す。
///
/// 応答メッセージはワイヤに Request ID を含まないため `None` を返す。
pub(crate) fn message_request_id(message: &ControlMessage) -> Option<u64> {
    match message {
        ControlMessage::Subscribe(m) => Some(m.request_id),
        ControlMessage::RequestUpdate(m) => Some(m.request_id),
        ControlMessage::Publish(m) => Some(m.request_id),
        ControlMessage::Fetch(m) => Some(m.request_id),
        ControlMessage::TrackStatus(m) => Some(m.request_id),
        ControlMessage::PublishNamespace(m) => Some(m.request_id),
        ControlMessage::SubscribeNamespace(m) => Some(m.request_id),
        ControlMessage::SubscribeTracks(m) => Some(m.request_id),
        _ => None,
    }
}

/// namespace の発見・告知機構の request メッセージかを返す。
///
/// 状態機械はこれらの request を受理すると *Received イベントを発行する
/// (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) /
/// §9.14 (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS))。
fn is_namespace_request(message: &ControlMessage) -> bool {
    matches!(
        message,
        ControlMessage::PublishNamespace(_)
            | ControlMessage::SubscribeNamespace(_)
            | ControlMessage::SubscribeTracks(_)
    )
}

/// `RequestKind` を Python 側の文字列へ変換する。
fn request_kind_to_python(kind: RequestKind) -> &'static str {
    match kind {
        RequestKind::Subscribe => "subscribe",
        RequestKind::Publish => "publish",
        RequestKind::Fetch => "fetch",
        RequestKind::TrackStatus => "track_status",
        RequestKind::PublishNamespace => "publish_namespace",
        RequestKind::SubscribeNamespace => "subscribe_namespace",
        RequestKind::SubscribeTracks => "subscribe_tracks",
    }
}

/// `TerminationReason` を Python 側の辞書へ変換する。
///
/// `peer_stream_reset` の `error_code` は `None` になりうる。`None` は peer が
/// アプリケーションエラーコードを載せなかったことを表す
/// (draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams))。
///
/// `goaway_timeout` は自側が request stream 上の GOAWAY の deadline 満了で送信方向を
/// reset したことを表す (draft-ietf-moq-transport-23 §9.2 (GOAWAY))。
fn termination_reason_to_python(
    py: Python<'_>,
    reason: &TerminationReason,
) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    match reason {
        TerminationReason::PeerStreamFin => {
            dict.set_item("kind", "peer_stream_fin")?;
        }
        TerminationReason::PeerStreamReset { error_code } => {
            dict.set_item("kind", "peer_stream_reset")?;
            dict.set_item("error_code", *error_code)?;
        }
        TerminationReason::LocalCancel => {
            dict.set_item("kind", "local_cancel")?;
        }
        TerminationReason::SupersededByPublish { new_request_id } => {
            dict.set_item("kind", "superseded_by_publish")?;
            dict.set_item("new_request_id", *new_request_id)?;
        }
        TerminationReason::MalformedTrack { reason } => {
            dict.set_item("kind", "malformed_track")?;
            dict.set_item("reason", *reason)?;
        }
        TerminationReason::GoawayTimeout => {
            dict.set_item("kind", "goaway_timeout")?;
        }
    }
    Ok(dict.unbind())
}

/// 保留したデータストリームを購読の確定後に再試行する。
///
/// 保留したストリームがなければ何もしない。購読が確定していれば状態機械がヘッダを
/// 受理し、保持していたオブジェクトがイベントとして返る。受信バイト列は
/// `data_buffers` にあるため、デコーダを捨てれば受信経路が作り直す。
fn retry_held_data_streams(session: &mut CoreSession, py: Python<'_>) -> PyResult<Vec<CoreEvent>> {
    if session.pending_data_streams.is_empty() {
        return Ok(Vec::new());
    }
    let mut events = Vec::new();
    for stream_id in session
        .pending_data_streams
        .iter()
        .copied()
        .collect::<Vec<_>>()
    {
        // 保留を解除してから回し直す。購読が確定していれば受理され、確定して
        // いなければ `hold_data_stream` が保留し直す
        session.pending_data_streams.remove(&stream_id);
        session.data_decoders.remove(&stream_id);
        let Some(stream_type) = session.data_stream_types.get(&stream_id).copied() else {
            // 種別を通知していないストリームは保留の対象にならない
            continue;
        };
        // 受信バイト列は `data_buffers` にあるため、デコーダを捨てれば作り直せる
        let (_objects, mut stream_events) =
            session.receive_buffered_data_stream(py, stream_id, stream_type)?;
        events.append(&mut stream_events);
    }
    Ok(events)
}

/// `TrackDataAcceptance` を Python 側の文字列へ変換する。
fn track_data_acceptance_to_python(acceptance: TrackDataAcceptance) -> &'static str {
    match acceptance {
        TrackDataAcceptance::Accepted => "accepted",
        TrackDataAcceptance::UnknownTrackAlias => "unknown_track_alias",
        TrackDataAcceptance::Discarded => "discarded",
        TrackDataAcceptance::FilteredOut => "filtered_out",
    }
}

/// `SubscriptionState` を Python 側の文字列へ変換する。
fn subscription_state_to_python(state: SubscriptionState) -> &'static str {
    match state {
        SubscriptionState::Pending => "pending",
        SubscriptionState::Established => "established",
        SubscriptionState::Terminated => "terminated",
    }
}

/// `FetchState` を Python 側の文字列へ変換する。
fn fetch_state_to_python(state: FetchState) -> &'static str {
    match state {
        FetchState::Pending => "pending",
        FetchState::Established => "established",
        FetchState::Terminated => "terminated",
    }
}

/// `TrackRole` を Python 側の文字列へ変換する。
fn track_role_to_python(role: TrackRole) -> &'static str {
    match role {
        TrackRole::Publisher => "publisher",
        TrackRole::Subscriber => "subscriber",
    }
}

/// `SubscriptionInitiator` を Python 側の文字列へ変換する。
fn subscription_initiator_to_python(initiator: SubscriptionInitiator) -> &'static str {
    match initiator {
        SubscriptionInitiator::Subscriber => "subscriber",
        SubscriptionInitiator::Publisher => "publisher",
    }
}

/// `Location` を Python の `(group_id, object_id)` へ変換する。
///
/// 状態機械は未確定の位置を `None` で表すため、`None` はそのまま `None` になる。
fn location_to_python(location: Option<&Location>) -> Option<(u64, u64)> {
    location.map(|location| (location.group_id, location.object_id))
}

/// 状態機械が保持する subscription 1 件を辞書へ書き出す。
///
/// 値はすべて状態機械から読んだスナップショットであり、参照しても状態は変化しない。
fn subscription_to_python(py: Python<'_>, subscription: &Subscription) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("request_id", subscription.request_id)?;
    dict.set_item("track_alias", subscription.track_alias)?;
    dict.set_item(
        "namespace",
        track_namespace_to_python(py, &subscription.track_namespace)?,
    )?;
    dict.set_item("track_name", PyBytes::new(py, &subscription.track_name))?;
    dict.set_item("state", subscription_state_to_python(subscription.state))?;
    dict.set_item("my_role", track_role_to_python(subscription.my_role))?;
    dict.set_item(
        "initiator",
        subscription_initiator_to_python(subscription.initiator),
    )?;
    // 配信を停止しているかを PAUSED パラメータで表す。draft-23 で FORWARD
    // パラメータは PAUSED に置き換わった
    // (draft-ietf-moq-transport-23 §9.19.18 (PAUSED Parameter))。
    // draft 由来の値であり、将来の改訂で変更される可能性がある
    dict.set_item("paused", subscription.paused)?;
    dict.set_item("subscriber_priority", subscription.subscriber_priority)?;
    dict.set_item("group_order", subscription.group_order)?;
    dict.set_item(
        "largest_location",
        location_to_python(subscription.largest_location.as_ref()),
    )?;
    dict.set_item(
        "largest_received_location",
        location_to_python(subscription.largest_received_location.as_ref()),
    )?;
    Ok(dict.unbind())
}

/// 状態機械が保持する fetch 1 件を辞書へ書き出す。
///
/// 値はすべて状態機械から読んだスナップショットであり、参照しても状態は変化しない。
fn fetch_to_python(py: Python<'_>, fetch: &Fetch) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("request_id", fetch.request_id)?;
    dict.set_item("state", fetch_state_to_python(fetch.state))?;
    dict.set_item("my_role", track_role_to_python(fetch.my_role))?;
    dict.set_item(
        "namespace",
        fetch
            .track_namespace
            .as_ref()
            .map(|namespace| track_namespace_to_python(py, namespace))
            .transpose()?,
    )?;
    dict.set_item(
        "track_name",
        fetch
            .track_name
            .as_deref()
            .map(|name| PyBytes::new(py, name)),
    )?;
    dict.set_item(
        "fetch_start",
        location_to_python(fetch.fetch_start.as_ref()),
    )?;
    dict.set_item(
        "end_location",
        location_to_python(fetch.end_location.as_ref()),
    )?;
    dict.set_item("expires_ms", fetch.expires_ms)?;
    dict.set_item("response_received", fetch.response_received)?;
    // Group Order は FETCH の GROUP_ORDER パラメータで要求された値であり、省略時は
    // `None` になる。Group ID の差分の解決方向と、届いた Group の順序検証に使う
    // (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter))。
    // draft 由来の値であり、将来の改訂で変更される可能性がある
    dict.set_item("group_order", fetch.group_order)?;
    Ok(dict.unbind())
}

/// 状態機械が保持する TRACK_STATUS 1 件を辞書へ書き出す。
///
/// 値はすべて状態機械から読んだスナップショットであり、参照しても状態は変化しない。
fn track_status_to_python(py: Python<'_>, entry: &TrackStatusEntry) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("request_id", entry.request_id)?;
    dict.set_item(
        "namespace",
        track_namespace_to_python(py, &entry.track_namespace)?,
    )?;
    dict.set_item("track_name", PyBytes::new(py, &entry.track_name))?;
    // 応答は未受信 (None) / TRACK_STATUS_OK / REQUEST_ERROR の 3 通りである
    // (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。
    // draft 由来の値であり、将来の改訂で変更される可能性がある
    let (response, largest_location) = match &entry.response {
        None => ("pending", None),
        Some(TrackStatusResponse::Ok {
            largest_location,
            expires_ms,
        }) => {
            dict.set_item("expires_ms", *expires_ms)?;
            ("ok", location_to_python(largest_location.as_ref()))
        }
        Some(TrackStatusResponse::Unsupported) => ("unsupported", None),
        Some(TrackStatusResponse::Error) => ("error", None),
    };
    dict.set_item("response", response)?;
    dict.set_item("largest_location", largest_location)?;
    // 自側の送信方向が閉じたか。`false` の間は応答を送れる。
    // 自側が publisher (responder) のとき、応答を送る前に peer が cancel すると
    // response を持たないまま終端するため、回収の判断に要る
    // (draft-ietf-moq-transport-23 §6.4.2.3 (Request Cancellation and Rejection))。
    dict.set_item("terminated", entry.terminated)?;
    Ok(dict.unbind())
}

/// REQUEST_ERROR の内容を辞書へ書き出す。
fn request_error_to_python(
    py: Python<'_>,
    dict: &Bound<'_, PyDict>,
    error: &RequestError,
) -> PyResult<()> {
    dict.set_item("error_code", error.error_code)?;
    dict.set_item("retry_interval", error.retry_interval)?;
    dict.set_item("reason", error.reason.as_str())?;
    match error.error_details.redirect() {
        Some(redirect) => {
            let value = PyDict::new(py);
            value.set_item("connect_uri", PyBytes::new(py, &redirect.connect_uri))?;
            value.set_item(
                "track_namespace",
                track_namespace_to_python(py, &redirect.track_namespace)?,
            )?;
            value.set_item("track_name", PyBytes::new(py, &redirect.track_name))?;
            dict.set_item("redirect", value)?;
        }
        None => dict.set_item("redirect", py.None())?,
    }
    Ok(())
}

/// Setup Options を Python 側の辞書へ変換する。
///
/// キーは Setup Option Type、値は偶数型なら `int`、奇数型なら `bytes` である。
/// AUTHORIZATION_TOKEN (0x03) は Token 構造を持つため辞書になり、SETUP では
/// 複数指定できるためリストで返す。
/// (draft-ietf-moq-transport-23 §9.1 (SETUP) / §16.4 (Setup Options))
///
/// `SetupOptions` は列挙 API を持たないため、エンコード結果を走査する。
fn setup_options_to_python(py: Python<'_>, options: &SetupOptions) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);

    // AUTHORIZATION_TOKEN は Token 構造であり生バイト列では意味を成さないため、
    // moqt-rs の accessor から取り出して Token の辞書にする
    let tokens = options.authorization_tokens();
    if !tokens.is_empty() {
        let list = PyList::empty(py);
        for token in tokens {
            let token = parameter_value_to_python(
                py,
                &MessageParameterValue::AuthorizationToken(token.clone()),
            )?;
            list.append(token)?;
        }
        dict.set_item(SETUP_OPTION_AUTHORIZATION_TOKEN, list)?;
    }

    // SETUP の本体は delta-key エンコードされた KVP 列である
    // (draft-ietf-moq-transport-23 §9.1 (SETUP))。偶数型は varint、
    // 奇数型は長さ付きバイト列として読む
    let mut buf = Vec::new();
    options.encode(&mut buf).map_err(runtime_error)?;

    let mut offset = 0;
    let mut previous_type = 0u64;
    while offset < buf.len() {
        let (delta, consumed) = varint::decode(&buf[offset..]).map_err(codec_error)?;
        offset += consumed;
        let option_type = previous_type
            .checked_add(delta)
            .ok_or_else(|| codec_error("setup option type overflow"))?;
        previous_type = option_type;

        if option_type.is_multiple_of(2) {
            let (value, consumed) = varint::decode(&buf[offset..]).map_err(codec_error)?;
            offset += consumed;
            dict.set_item(option_type, value)?;
            continue;
        }

        let (length, consumed) = varint::decode(&buf[offset..]).map_err(codec_error)?;
        offset += consumed;
        let length =
            usize::try_from(length).map_err(|_| codec_error("setup option length is too large"))?;
        let end = offset
            .checked_add(length)
            .ok_or_else(|| codec_error("setup option length is too large"))?;
        if buf.len() < end {
            return Err(codec_error(
                "setup option length exceeds the remaining bytes",
            ));
        }
        // AUTHORIZATION_TOKEN は Token 構造として別途取り出し済みである
        if option_type != SETUP_OPTION_AUTHORIZATION_TOKEN {
            dict.set_item(option_type, PyBytes::new(py, &buf[offset..end]))?;
        }
        offset = end;
    }

    Ok(dict.unbind())
}

/// Python 側の値から Setup Option の値を作る。
///
/// 偶数型の Setup Option は varint、奇数型は長さ付きバイト列で表現する
/// (draft-ietf-moq-transport-23 §16.4 (Setup Options))。AUTHORIZATION_TOKEN (0x03)
/// だけは Token 構造を持つ
/// (draft-ietf-moq-transport-23 §9.1.4 (AUTHORIZATION TOKEN))。
fn setup_option_value_from_python(
    option_type: u64,
    value: &Bound<'_, PyAny>,
) -> PyResult<SetupOptionValue> {
    if option_type == SETUP_OPTION_AUTHORIZATION_TOKEN {
        return Ok(SetupOptionValue::AuthorizationToken(
            authorization_token_from_python(value)?,
        ));
    }
    if option_type.is_multiple_of(2) {
        return Ok(SetupOptionValue::VarInt(value.extract::<u64>()?));
    }
    Ok(SetupOptionValue::Bytes(value.extract::<Vec<u8>>()?))
}

/// Python 側の値から AUTHORIZATION_TOKEN の Token 構造を作る。
///
/// `kind` で種別を指定する辞書と、`(token_type, token_value)` のタプルを受け付ける。
/// 種別は draft-ietf-moq-transport-23 §8.9 (Authorization Token Compression) の
/// DELETE / REGISTER / USE_ALIAS / USE_VALUE である。
///
/// 辞書が取るキーは種別ごとに異なる。
///
/// - `delete` / `use_alias`: `alias`
/// - `register`: `alias` / `token_type` / `token_value`
/// - `use_value`: `token_type` / `token_value`
///
/// この節番号・規則は draft 由来であり将来の改訂で変更されうる。
fn authorization_token_from_python(value: &Bound<'_, PyAny>) -> PyResult<AuthorizationToken> {
    let Ok(dict) = value.cast::<PyDict>() else {
        // Alias を使わない USE_VALUE はタプルでも指定できる
        let (token_type, token_value) = value.extract::<(u64, Vec<u8>)>()?;
        return Ok(AuthorizationToken::UseValue {
            token_type,
            token_value,
        });
    };

    let kind = token_str_item(dict, "kind")?;
    match kind.as_str() {
        "delete" => Ok(AuthorizationToken::Delete {
            alias: token_varint_item(dict, "alias")?,
        }),
        "register" => Ok(AuthorizationToken::Register {
            alias: token_varint_item(dict, "alias")?,
            token_type: token_varint_item(dict, "token_type")?,
            token_value: token_bytes_item(dict, "token_value")?,
        }),
        "use_alias" => Ok(AuthorizationToken::UseAlias {
            alias: token_varint_item(dict, "alias")?,
        }),
        "use_value" => Ok(AuthorizationToken::UseValue {
            token_type: token_varint_item(dict, "token_type")?,
            token_value: token_bytes_item(dict, "token_value")?,
        }),
        other => Err(PyValueError::new_err(format!(
            "unknown authorization token kind: {other}"
        ))),
    }
}

/// AUTHORIZATION_TOKEN の辞書から必須の種別名を取り出す。
fn token_str_item(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<String> {
    let item = dict
        .get_item(key)?
        .ok_or_else(|| PyValueError::new_err(format!("authorization token requires {key}")))?;
    item.extract::<String>()
}

/// AUTHORIZATION_TOKEN の辞書から必須の varint 値を取り出す。
fn token_varint_item(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<u64> {
    let item = dict
        .get_item(key)?
        .ok_or_else(|| PyValueError::new_err(format!("authorization token requires {key}")))?;
    item.extract::<u64>()
}

/// AUTHORIZATION_TOKEN の辞書から必須のバイト列を取り出す。
fn token_bytes_item(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<Vec<u8>> {
    let item = dict
        .get_item(key)?
        .ok_or_else(|| PyValueError::new_err(format!("authorization token requires {key}")))?;
    item.extract::<Vec<u8>>()
}

/// 制御メッセージを Python 側の辞書へ変換する。
pub(crate) fn message_body_to_python(
    py: Python<'_>,
    message: &ControlMessage,
) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    match message {
        ControlMessage::Setup(setup) => {
            dict.set_item("options", setup_options_to_python(py, &setup.options)?)?;
        }
        ControlMessage::Goaway(goaway) => {
            dict.set_item("new_session_uri", PyBytes::new(py, &goaway.new_session_uri))?;
            dict.set_item("timeout", goaway.timeout)?;
        }
        ControlMessage::RequestOk(RequestOk {
            parameters,
            track_properties,
        }) => {
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
            dict.set_item(
                "track_properties",
                track_properties_to_python(py, track_properties)?,
            )?;
        }
        ControlMessage::RequestError(error) => request_error_to_python(py, &dict, error)?,
        ControlMessage::Subscribe(Subscribe {
            request_id,
            track_namespace,
            track_name,
            parameters,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, track_namespace)?,
            )?;
            dict.set_item("track_name", PyBytes::new(py, track_name))?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::SubscribeOk(SubscribeOk {
            track_alias,
            parameters,
            track_properties,
        }) => {
            dict.set_item("track_alias", *track_alias)?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
            dict.set_item(
                "track_properties",
                track_properties_to_python(py, track_properties)?,
            )?;
        }
        ControlMessage::RequestUpdate(RequestUpdate {
            request_id,
            parameters,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::Publish(Publish {
            request_id,
            track_namespace,
            track_name,
            track_alias,
            parameters,
            track_properties,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, track_namespace)?,
            )?;
            dict.set_item("track_name", PyBytes::new(py, track_name))?;
            dict.set_item("track_alias", *track_alias)?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
            dict.set_item(
                "track_properties",
                track_properties_to_python(py, track_properties)?,
            )?;
        }
        ControlMessage::PublishDone(PublishDone {
            status_code,
            stream_count,
            reason,
        }) => {
            dict.set_item("status_code", *status_code)?;
            dict.set_item("stream_count", *stream_count)?;
            dict.set_item("reason", reason.as_str())?;
        }
        ControlMessage::PublishStateNotify(PublishStateNotify { parameters }) => {
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::Fetch(fetch) => {
            dict.set_item("request_id", fetch.request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, &fetch.track_namespace)?,
            )?;
            dict.set_item("track_name", PyBytes::new(py, &fetch.track_name))?;
            dict.set_item(
                "parameters",
                message_parameters_to_python(py, &fetch.parameters)?,
            )?;
        }
        ControlMessage::TrackStatus(TrackStatus {
            request_id,
            track_namespace,
            track_name,
            parameters,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, track_namespace)?,
            )?;
            dict.set_item("track_name", PyBytes::new(py, track_name))?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::PublishNamespace(PublishNamespace {
            request_id,
            track_namespace,
            parameters,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, track_namespace)?,
            )?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::SubscribeNamespace(SubscribeNamespace {
            request_id,
            track_namespace,
            parameters,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, track_namespace)?,
            )?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::SubscribeTracks(SubscribeTracks {
            request_id,
            track_namespace,
            parameters,
        }) => {
            dict.set_item("request_id", *request_id)?;
            dict.set_item(
                "track_namespace",
                track_namespace_to_python(py, track_namespace)?,
            )?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        // NAMESPACE / NAMESPACE_DONE / PUBLISH_SKIPPED は応答 stream で届くメッセージであり、
        // wire に Request ID を含まない。運ぶのは要求の prefix の後ろの suffix だけである
        // (draft-ietf-moq-transport-23 §9.15 (NAMESPACE) / §9.16 (NAMESPACE_DONE) /
        // §9.18 (PUBLISH_SKIPPED))。
        ControlMessage::Namespace(Namespace {
            track_namespace_suffix,
            parameters,
        }) => {
            dict.set_item(
                "track_namespace_suffix",
                track_namespace_to_python(py, track_namespace_suffix)?,
            )?;
            dict.set_item("parameters", message_parameters_to_python(py, parameters)?)?;
        }
        ControlMessage::NamespaceDone(NamespaceDone {
            track_namespace_suffix,
        }) => {
            dict.set_item(
                "track_namespace_suffix",
                track_namespace_to_python(py, track_namespace_suffix)?,
            )?;
        }
        ControlMessage::PublishSkipped(PublishSkipped {
            track_namespace_suffix,
            track_name,
        }) => {
            dict.set_item(
                "track_namespace_suffix",
                track_namespace_to_python(py, track_namespace_suffix)?,
            )?;
            dict.set_item("track_name", PyBytes::new(py, track_name))?;
        }
    }
    Ok(dict.unbind())
}

/// sans I/O セッション状態機械が返すイベント。
///
/// 種別ごとに意味を持つ属性だけが入る。どの属性が有効かは `kind` で決まる。
#[pyclass(name = "Event", frozen)]
pub(crate) struct CoreEvent {
    kind: &'static str,
    data: Option<Vec<u8>>,
    code: Option<u64>,
    reason: Option<String>,
    /// 対象 request の Request ID (request 系イベントのみ)。
    request_id: Option<u64>,
    /// 対象データストリームの ID (data stream 系イベントのみ)。
    stream_id: Option<u64>,
    /// RESET_STREAM の reliable size (RESET_STREAM_AT の場合のみ)。
    reliable_size: Option<u64>,
    /// メッセージを送信した後にストリームを FIN するか。
    fin: Option<bool>,
    /// メッセージ本体 (送信系は送信内容、受信系は受信内容)。
    message: Option<Py<PyDict>>,
    /// メッセージの生バイト列 (Type + Length + Message Body)。
    ///
    /// 受信系イベントではそのまま peer へ中継できる形で保持する。
    message_data: Option<Vec<u8>>,
    /// オブジェクトの受理結果 (object イベントのみ)。
    acceptance: Option<&'static str>,
    /// 受信したオブジェクトの Object ID (object イベントのみ)。
    object_id: Option<u64>,
    /// 受信した data stream の Track Alias (object イベントのみ)。
    track_alias: Option<u64>,
    /// 受信した data stream の Group ID (object イベントのみ)。
    group_id: Option<u64>,
    /// 受信したオブジェクトの Object Status (object イベントのみ)。
    ///
    /// ペイロード長 0 のオブジェクトだけが持ち、非 0 長では `None` になる
    /// (draft-ietf-moq-transport-23 §11.1.1 (Object Status))。
    status: Option<u64>,
    /// 受信したオブジェクトの Properties の生バイト (object イベントのみ)。
    ///
    /// `Properties Length (varint) | Properties データ` の形である。データグラムと
    /// subgroup のどちらでも同じ形であり、アプリは `ObjectProperties.decode` で解釈する
    /// (draft-ietf-moq-transport-23 §16.8 (Properties) Table 15)。
    properties: Option<Vec<u8>>,
    /// 受信したデータストリームの Publisher Priority (object イベントのみ)。
    ///
    /// `None` は DEFAULT_PRIORITY bit が立ち、購読の優先度を継承することを示す
    /// (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    publisher_priority: Option<u8>,
    /// 受信したオブジェクトを含む subgroup の Subgroup ID (object イベントのみ)。
    ///
    /// ヘッダが Subgroup ID を最初の Object ID として決めるモードでも、最初の
    /// Object を受信した時点で確定した値が入る
    /// (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    subgroup_id: Option<u64>,
    /// 受信したメッセージのパラメータ。
    parameters: Option<Py<PyDict>>,
    /// 受信した応答メッセージの Track Properties。
    ///
    /// 応答が Track Properties を運ぶ場合は型番号をキーにした辞書が入り、運ばない
    /// 応答では空の辞書になる。応答以外のメッセージでは `None` になる。表現は
    /// `moqt.moqt.Message.track_properties` と同じである
    /// (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
    track_properties: Option<Py<PyDict>>,
}

impl CoreEvent {
    fn simple(kind: &'static str) -> Self {
        Self {
            kind,
            data: None,
            code: None,
            reason: None,
            request_id: None,
            stream_id: None,
            reliable_size: None,
            fin: None,
            message: None,
            message_data: None,
            acceptance: None,
            object_id: None,
            track_alias: None,
            group_id: None,
            status: None,
            properties: None,
            publisher_priority: None,
            subgroup_id: None,
            parameters: None,
            track_properties: None,
        }
    }

    fn established() -> Self {
        Self::simple("established")
    }

    /// 受信したオブジェクトを表すイベントを作る。
    ///
    /// `parts` の `properties` はデータグラムと subgroup で同じ形にする。
    /// `publisher_priority` はデータグラムでは DEFAULT_PRIORITY bit が立っている場合だけ
    /// `None` になり、`subgroup_id` はデータグラムでは常に `None` になる
    /// (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    fn object(stream_id: Option<u64>, parts: ObjectEventParts) -> Self {
        Self {
            stream_id,
            object_id: Some(parts.object_id),
            data: Some(parts.payload),
            acceptance: Some(parts.acceptance),
            track_alias: parts.track_alias,
            group_id: parts.group_id,
            status: parts.status,
            properties: parts.properties,
            publisher_priority: parts.publisher_priority,
            subgroup_id: parts.subgroup_id,
            ..Self::simple("object")
        }
    }

    fn send_control(data: Vec<u8>) -> Self {
        Self {
            data: Some(data),
            ..Self::simple("send_control")
        }
    }

    fn close(code: u64, reason: &str) -> Self {
        Self {
            code: Some(code),
            reason: Some(reason.to_string()),
            ..Self::simple("close")
        }
    }

    /// peer 起点のセッション終了を表すイベントを作る。
    ///
    /// 自側が決めた `close` と区別する。transport は既に閉じているため、I/O 層は
    /// このイベントで接続を閉じ直さない。
    fn peer_closed(code: u64, reason: &str) -> Self {
        Self {
            code: Some(code),
            reason: Some(reason.to_string()),
            ..Self::simple("peer_closed")
        }
    }

    fn with_message(
        kind: &'static str,
        message: Py<PyDict>,
        message_data: Vec<u8>,
        request_id: Option<u64>,
        parameters: Option<Py<PyDict>>,
    ) -> Self {
        Self {
            request_id,
            message: Some(message),
            message_data: Some(message_data),
            parameters,
            ..Self::simple(kind)
        }
    }

    /// 受信した応答メッセージが運ぶ Track Properties を設定する。
    fn with_track_properties(mut self, track_properties: Option<Py<PyDict>>) -> Self {
        self.track_properties = track_properties;
        self
    }

    /// 送信元のストリーム ID を設定する。
    fn on_stream(mut self, stream_id: u64) -> Self {
        self.stream_id = Some(stream_id);
        self
    }
}

/// 制御メッセージの生バイト列から Track Properties を取り出す。
///
/// request stream の先頭メッセージは状態機械がイベントを発行しないため、moqt-py が
/// メッセージ本体からイベントを組み立てる。Track Properties を運ぶメッセージ
/// (SUBSCRIBE_OK / REQUEST_OK) が先頭に届いた場合はここで復号する。状態機械が発行する
/// `RequestOkReceived` は `track_properties` を直接運ぶため、この関数を使わない。
/// Track Properties を運ばないメッセージと、まだ本文全体が揃っていないバイト列では
/// `None` を返す。
/// (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))
pub(crate) fn decode_track_properties_data(
    py: Python<'_>,
    data: &[u8],
) -> PyResult<Option<Py<PyDict>>> {
    let Some((message, _consumed)) = decode_control_message(data).map_err(runtime_error)? else {
        return Ok(None);
    };
    let properties = match message {
        ControlMessage::SubscribeOk(message) => Some(message.track_properties),
        ControlMessage::RequestOk(message) => Some(message.track_properties),
        _ => None,
    };
    match properties {
        Some(properties) => Ok(Some(track_properties_to_python(py, &properties)?)),
        None => Ok(None),
    }
}

/// transport が通知したセッション終了コードを、既知の Session Termination コードとして
/// 扱える値へ正規化する。
///
/// 未知のコード (greasing 値) は `SESSION_INTERNAL_ERROR` になる。peer 起点の終了で
/// transport から受け取った `code` を分類するために使う
/// (draft-ietf-moq-transport-23 §13 (Grease))。
#[pyfunction]
pub(crate) fn normalize_session_termination_code(code: u64) -> u64 {
    shiguredo_moqt::error::normalize_session_termination_code(code)
}

#[pymethods]
impl CoreEvent {
    /// イベント種別。
    #[getter]
    fn kind(&self) -> &'static str {
        self.kind
    }

    /// 制御ストリームへ書き込むバイト列 (send_control のみ)。
    #[getter]
    fn data(&self, py: Python<'_>) -> Option<Py<PyBytes>> {
        self.data
            .as_ref()
            .map(|data| PyBytes::new(py, data).unbind())
    }

    /// セッション終了コード、またはストリームのエラーコード。
    #[getter]
    fn code(&self) -> Option<u64> {
        self.code
    }

    /// セッション終了理由 (close のみ)。
    #[getter]
    fn reason(&self) -> Option<&str> {
        self.reason.as_deref()
    }

    /// 対象 request の Request ID。
    #[getter]
    fn request_id(&self) -> Option<u64> {
        self.request_id
    }

    /// 対象データストリームの ID。
    #[getter]
    fn stream_id(&self) -> Option<u64> {
        self.stream_id
    }

    /// オブジェクトの受理結果 (object イベントのみ)。
    ///
    /// `accepted` / `unknown_track_alias` / `discarded` / `filtered_out` のいずれかである。
    #[getter]
    fn acceptance(&self) -> Option<&'static str> {
        self.acceptance
    }

    /// 受信したオブジェクトの Object ID (object イベントのみ)。
    #[getter]
    fn object_id(&self) -> Option<u64> {
        self.object_id
    }

    /// 受信した data stream の Track Alias (object イベントのみ)。
    ///
    /// data stream は Request ID ではなく Track Alias で購読を特定するため、
    /// 購読との対応付けに使う。
    #[getter]
    fn track_alias(&self) -> Option<u64> {
        self.track_alias
    }

    /// 受信した data stream の Group ID (object イベントのみ)。
    #[getter]
    fn group_id(&self) -> Option<u64> {
        self.group_id
    }

    /// 受信したオブジェクトの Object Status (object イベントのみ)。
    ///
    /// ペイロード長 0 のオブジェクトだけが持ち、非 0 長では `None` になる。
    /// (draft-ietf-moq-transport-23 §11.1.1 (Object Status))
    #[getter]
    fn status(&self) -> Option<u64> {
        self.status
    }

    /// 受信したオブジェクトの Properties の生バイト (object イベントのみ)。
    ///
    /// `Properties Length (varint) | Properties データ` の形であり、データグラムと
    /// subgroup のどちらでも同じである。`ObjectProperties.decode` で解釈する。
    #[getter]
    fn properties(&self, py: Python<'_>) -> Option<Py<PyBytes>> {
        self.properties
            .as_ref()
            .map(|value| PyBytes::new(py, value).unbind())
    }

    /// 受信したデータストリームの Publisher Priority (object イベントのみ)。
    ///
    /// `None` は DEFAULT_PRIORITY bit が立ち、購読の優先度を継承することを示す。
    #[getter]
    fn publisher_priority(&self) -> Option<u8> {
        self.publisher_priority
    }

    /// 受信したオブジェクトを含む subgroup の Subgroup ID (object イベントのみ)。
    ///
    /// ヘッダが Subgroup ID を最初の Object ID として決めるモードでも、最初の
    /// Object を受信した時点で確定した値が入る
    /// (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    #[getter]
    fn subgroup_id(&self) -> Option<u64> {
        self.subgroup_id
    }

    /// RESET_STREAM の reliable size。
    #[getter]
    fn reliable_size(&self) -> Option<u64> {
        self.reliable_size
    }

    /// メッセージ送信後にストリームを FIN するか。
    #[getter]
    fn fin(&self) -> Option<bool> {
        self.fin
    }

    /// 送信すべきメッセージ本体。
    #[getter]
    fn message(&self, py: Python<'_>) -> Option<Py<PyDict>> {
        self.message.as_ref().map(|message| message.clone_ref(py))
    }

    /// メッセージの生バイト列 (Type + Length + Message Body)。
    ///
    /// 受信系イベントでは、そのまま peer へ中継できる形のバイト列になる。
    #[getter]
    fn message_data(&self, py: Python<'_>) -> Option<Py<PyBytes>> {
        self.message_data
            .as_ref()
            .map(|data| PyBytes::new(py, data).unbind())
    }

    /// 受信したメッセージのパラメータ。
    #[getter]
    fn parameters(&self, py: Python<'_>) -> Option<Py<PyDict>> {
        self.parameters
            .as_ref()
            .map(|parameters| parameters.clone_ref(py))
    }

    /// 受信した応答メッセージの Track Properties。
    ///
    /// 応答が Track Properties を運ぶ場合は型番号をキーにした辞書が入り、運ばない
    /// 応答では空の辞書になる。応答以外のメッセージでは `None` になる
    /// (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
    #[getter]
    fn track_properties(&self, py: Python<'_>) -> Option<Py<PyDict>> {
        self.track_properties
            .as_ref()
            .map(|track_properties| track_properties.clone_ref(py))
    }

    fn __repr__(&self) -> String {
        format!("Event(kind={:?})", self.kind)
    }
}

/// request stream をどちら側が開始したか。
///
/// MOQT の応答メッセージはワイヤに Request ID を含まないため、ストリームと
/// Request ID の対応は I/O 層が保持する
/// (draft-ietf-moq-transport-23 §9.4 (REQUEST_ERROR) の Request ID 省略)。
#[derive(Debug)]
enum RequestStreamRole {
    /// 自側が開始した request のストリーム。応答はこの Request ID で処理する。
    Local { request_id: u64 },
    /// peer が開始した request のストリーム。最初のメッセージが運んだ Request ID を保持する。
    Peer { request_id: u64 },
}

/// peer から受信中の data stream のデコーダ。
///
/// stream type は最初の断片で確定するため、デコーダは種別ごとに用意する。
enum DataStreamDecoder {
    Subgroup(SubgroupStreamDecoder),
    Fetch(Box<FetchStreamDecoder>),
    /// padding stream はバイト列を読み捨てるだけである
    /// (draft-ietf-moq-transport-23 §11.5.1 (Padding Streams))。
    Padding,
}

/// 受信したオブジェクトのイベントを組み立てる値。
///
/// データストリームとデータグラムで共通の値をまとめる。
#[derive(Debug, Clone)]
struct ObjectEventParts {
    /// Object ID。
    object_id: u64,
    /// ペイロード。
    payload: Vec<u8>,
    /// 受理結果。
    acceptance: &'static str,
    /// Track Alias。データグラムと subgroup はヘッダが運ぶ。
    track_alias: Option<u64>,
    /// Group ID。
    group_id: Option<u64>,
    /// Object Status。ペイロード長 0 のオブジェクトだけが持つ。
    status: Option<u64>,
    /// Properties の生バイト。
    properties: Option<Vec<u8>>,
    /// Publisher Priority。データストリームだけが持つ。
    publisher_priority: Option<u8>,
    /// Subgroup ID。データストリームだけが持つ。
    subgroup_id: Option<u64>,
}

/// 受信中のデータストリームのヘッダ情報。
///
/// subgroup ヘッダはストリームごとに 1 度だけ届き、以降のオブジェクトがその値を
/// 引き継ぐ。オブジェクトのイベントへ載せるために保持する。
#[derive(Debug, Clone, Copy)]
struct DataHeaderInfo {
    /// Track Alias。
    track_alias: u64,
    /// Group ID。
    group_id: u64,
    /// Publisher Priority。`None` は購読の優先度を継承する。
    publisher_priority: Option<u8>,
    /// Subgroup ID。`None` はヘッダが Subgroup ID を持たない。
    subgroup_id: Option<u64>,
}

/// 1 本の MOQT Transport Session に対応する sans I/O セッション状態機械。
///
/// ストリームの実体には触れない。呼び出し側が peer のストリーム種別を判定して
/// `receive_*` を呼び、戻り値のイベントに従ってバイト列を送る。
/// relay 全体の routing / fan-out / cache / policy は扱わない。
#[pyclass(name = "Session")]
pub(crate) struct CoreSession {
    session: Session,
    /// 制御ストリームの受信バッファ (先頭の SETUP からデコードする)。
    control_decoder: MessageDecoder,
    /// request stream ごとの受信バッファ。
    request_buffers: StreamBuffers,
    /// request stream の役割と、自側が開始した request の Request ID。
    request_streams: HashMap<u64, RequestStreamRole>,
    /// data stream ごとの受信バッファ。
    data_buffers: StreamBuffers,
    /// stream type を通知済みの data stream と、そのデコーダ。
    data_decoders: HashMap<u64, DataStreamDecoder>,
    /// 受信中のデータストリームのヘッダ情報 (subgroup ヘッダで確定する)。
    data_headers: HashMap<u64, DataHeaderInfo>,
    /// ペイロードの到着を待っている subgroup オブジェクト (stream_id 索引)。
    ///
    /// WebTransport の受信 fragment 境界はオブジェクト境界と一致しない。オブジェクトの
    /// ヘッダだけが届いた時点でデコーダはペイロード消費待ちになり、次のオブジェクトを
    /// 読めなくなるため、ヘッダをデコード済みのオブジェクトをここへ保留する。
    pending_subgroup_objects: HashMap<u64, DecodedSubgroupObject>,
    /// ペイロードの到着を待っている fetch オブジェクト (stream_id 索引)。
    pending_fetch_entries: HashMap<u64, DecodedFetchEntry>,
    /// peer が SETUP で宣言した Setup Option。
    ///
    /// 状態機械は peer の Setup Options をそのまま保持しないため、受信時に控える。
    /// SETUP を受信していない場合は `None`。
    peer_setup_options: Option<SetupOptions>,
    /// 状態機械が通知した直近のエラー理由 (診断用)。
    ///
    /// ライブラリがプロトコル違反を検出するとセッションを閉じるイベントを
    /// 発行する。その理由を Python 側から参照できるように保持する。
    last_error: Option<String>,
    /// stream type を状態機械へ通知済みのデータストリームと、その種別。
    ///
    /// MOQT の単方向ストリームは先頭に stream type を持つ
    /// (draft-ietf-moq-transport-23 §6.4.1 (Unidirectional Streams))。
    /// 種別はデコーダの作成にも使うため保持する。
    data_stream_types: HashMap<u64, DataStreamType>,
    /// ヘッダをデコード済みのデータストリーム。
    data_headers_decoded: HashSet<u64>,
    /// fetch ストリーム ID から FETCH_HEADER が運んだ Request ID への対応。
    fetch_stream_requests: HashMap<u64, u64>,
    /// 購読が確定していないために保留しているデータストリーム。
    pending_data_streams: HashSet<u64>,
    /// 購読と無関係な Track Alias 宛てのデータで以後無視するデータストリーム。
    ignored_data_streams: HashSet<u64>,
    started: bool,
    established: bool,
}

/// Python 側の接続方式を状態機械の transport へ変換する。
///
/// `moqt.moq.Transport` の値を受け取る。WebTransport over HTTP/2 と HTTP/3 は、状態機械
/// から見れば同じ WebTransport である (違いは I/O 層の ALPN とフレーミングだけである)。
/// QMux は WebTransport ではないため、HTTP 層が URI を運ばない点で QUIC と同じ扱いになる
/// (draft-nandakumar-moq-qmux-moqt-00 §4.1 (Stream Mapping))。ただし状態機械は transport を
/// 区別して保持するため、QUIC へ丸めず QMux として伝える。状態機械は AUTHORITY と PATH を
/// WebTransport に限って拒否するので、QMux を WebTransport に写すと SETUP が
/// INVALID_AUTHORITY / INVALID_PATH で閉じられる
/// (draft-ietf-moq-transport-23 §9.1.1 (AUTHORITY) / §9.1.2 (PATH))。
fn transport_from_python(transport: &str) -> PyResult<Transport> {
    match transport {
        "quic" => Ok(Transport::Quic),
        "qmux" => Ok(Transport::Qmux),
        "wt-h2" | "wt-h3" => Ok(Transport::WebTransport),
        other => Err(PyValueError::new_err(format!(
            "transport must be \"quic\", \"qmux\", \"wt-h2\" or \"wt-h3\", got {other:?}"
        ))),
    }
}

impl CoreSession {
    fn new(
        client: bool,
        implementation: &str,
        setup_options: Option<&Bound<'_, PyDict>>,
        transport: &str,
    ) -> PyResult<Self> {
        if implementation.is_empty() {
            return Err(PyValueError::new_err("implementation must not be empty"));
        }
        if implementation.len() > u16::MAX as usize {
            return Err(PyValueError::new_err(format!(
                "implementation is too long: expected at most {} bytes, got {} bytes",
                u16::MAX,
                implementation.len()
            )));
        }

        let mut options = SetupOptions::new();
        options.push(SetupOption {
            // draft-ietf-moq-transport-23 §9.1.5 (MOQT IMPLEMENTATION)。
            // draft 由来の値であり、将来の改訂で変更される可能性がある。
            option_type: SETUP_OPTION_MOQT_IMPLEMENTATION,
            value: SetupOptionValue::Bytes(implementation.as_bytes().to_vec()),
        });

        // アプリが指定した Setup Option を追加する。MOQT_IMPLEMENTATION は
        // `implementation` 引数が担うため、二重に指定させない
        if let Some(setup_options) = setup_options {
            for (key, item) in setup_options.iter() {
                let option_type = key.extract::<u64>()?;
                if option_type == SETUP_OPTION_MOQT_IMPLEMENTATION {
                    return Err(PyValueError::new_err(
                        "MOQT_IMPLEMENTATION is specified by the implementation argument",
                    ));
                }
                options.push(SetupOption {
                    option_type,
                    value: setup_option_value_from_python(option_type, &item)?,
                });
            }
        }

        let transport = transport_from_python(transport)?;
        let session = if client {
            Session::new_client(transport, options)
        } else {
            Session::new_server(transport, options)
        }
        .map_err(runtime_error)?;

        Ok(Self {
            session,
            control_decoder: MessageDecoder::new(DEFAULT_MAX_CONTROL_MESSAGE_SIZE),
            request_buffers: StreamBuffers::default(),
            request_streams: HashMap::new(),
            data_buffers: StreamBuffers::default(),
            data_decoders: HashMap::new(),
            data_headers: HashMap::new(),
            pending_subgroup_objects: HashMap::new(),
            pending_fetch_entries: HashMap::new(),
            peer_setup_options: None,
            last_error: None,
            data_stream_types: HashMap::new(),
            data_headers_decoded: HashSet::new(),
            fetch_stream_requests: HashMap::new(),
            pending_data_streams: HashSet::new(),
            ignored_data_streams: HashSet::new(),
            started: false,
            established: false,
        })
    }

    /// データストリームの種別を状態機械へ通知し、通知済みの種別を返す。
    ///
    /// 通知はストリームごとに 1 度だけ行う。既に通知済みの場合はその種別を返す。
    fn notify_data_stream_type(
        &mut self,
        stream_id: u64,
        stream_type: Option<u64>,
    ) -> PyResult<DataStreamType> {
        if let Some(stream_type) = self.data_stream_types.get(&stream_id) {
            return Ok(*stream_type);
        }
        let Some(stream_type) = stream_type else {
            return Err(PyValueError::new_err(format!(
                "stream type is required for the first fragment of data stream {stream_id}"
            )));
        };
        let stream_type = self
            .session
            .recv_data_stream_type(DataStreamId(stream_id), stream_type)
            .map_err(runtime_error)?;
        self.data_stream_types.insert(stream_id, stream_type);
        Ok(stream_type)
    }

    /// 種別ごとのデコーダを用意する。
    ///
    /// fetch ストリームは先頭の FETCH_HEADER が Request ID を運び、Group Order は
    /// FETCH 要求ごとに決まる。Group Order は Group ID の差分の解決方向と届いた
    /// Group の順序検証に使うため、ヘッダをデコードできるまでデコーダを作らない。
    /// ヘッダがまだ揃っていない場合は `None` を返し、続きの断片を待つ
    /// (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter))。
    /// この節番号・規則は draft 由来であり将来の改訂で変更されうる。
    fn create_data_decoder(
        &self,
        stream_type: DataStreamType,
        buffered: &[u8],
    ) -> PyResult<Option<DataStreamDecoder>> {
        // 種別ごとのデコーダを用意する。padding stream は読み捨てるだけである
        let decoder = match stream_type {
            DataStreamType::Subgroup => DataStreamDecoder::Subgroup(SubgroupStreamDecoder::new()),
            DataStreamType::Fetch => {
                let Some(group_order) = self.resolve_fetch_group_order(buffered)? else {
                    return Ok(None);
                };
                DataStreamDecoder::Fetch(Box::new(
                    FetchStreamDecoder::new_with_group_order(group_order).map_err(runtime_error)?,
                ))
            }
            DataStreamType::Padding => DataStreamDecoder::Padding,
        };
        Ok(Some(decoder))
    }

    /// 受信した fetch ストリームの Group Order を FETCH_HEADER から解決する。
    ///
    /// FETCH_HEADER は Request ID だけを運ぶため、状態機械が保持する request から
    /// Group Order を引く。通常の FETCH 応答は fetch、fill fetch stream は起因した
    /// subscription に紐づく (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。
    /// 省略された要求では既定値 Ascending (0x1) になる
    /// (draft-ietf-moq-transport-23 §10.5 (DEFAULT PUBLISHER GROUP ORDER))。
    /// ヘッダがまだ揃っていない場合は `None` を返し、呼び出し側は続きの断片を待つ。
    /// この節番号・規則は draft 由来であり将来の改訂で変更されうる。
    fn resolve_fetch_group_order(&self, buffered: &[u8]) -> PyResult<Option<u8>> {
        let header = match FetchHeader::decode(buffered) {
            Ok((header, _)) => header,
            Err(MessageError::UnexpectedEof) => return Ok(None),
            Err(error) => return Err(runtime_error(error)),
        };
        let group_order = self
            .session
            .fetch(header.request_id)
            .and_then(|fetch| fetch.group_order)
            .or_else(|| {
                self.session
                    .subscription(header.request_id)
                    .and_then(|subscription| subscription.group_order)
            })
            .unwrap_or(DEFAULT_PUBLISHER_GROUP_ORDER_ASCENDING);
        Ok(Some(group_order))
    }

    /// 終端したデータストリームのデコーダがオブジェクトの途中で終わっていないかを調べる。
    ///
    /// `SubgroupStreamDecoder::finish` / `FetchStreamDecoder::finish` は、ヘッダ未受信・
    /// オブジェクトヘッダの途中・未消費ペイロードのいずれかが残っていれば
    /// `UnexpectedEof` を返す。ヘッダのみでオブジェクトを持たない空の Subgroup と
    /// 空の FETCH 応答は正常として受理する
    /// (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams) /
    /// §9.11 (FETCH))。padding stream はバイト列を読み捨てるだけでオブジェクトを
    /// 持たない (draft-ietf-moq-transport-23 §11.5.1 (Padding Streams))。
    /// この節番号・規則は draft 由来であり将来の改訂で変更されうる。
    fn take_mid_object_fin(&mut self, stream_id: u64) -> bool {
        match self.data_decoders.remove(&stream_id) {
            Some(DataStreamDecoder::Subgroup(decoder)) => decoder.finish().is_err(),
            Some(DataStreamDecoder::Fetch(decoder)) => decoder.finish().is_err(),
            Some(DataStreamDecoder::Padding) | None => false,
        }
    }

    /// ヘッダを受理できなかった subgroup ストリームを保留する。
    ///
    /// デコーダを破棄して受信バイト列を `data_buffers` に残す。購読が確定したあとに
    /// `retry_held_data_streams` が保持したバイト列からデコーダを作り直して回す。
    /// 保留の本数が上限を超えたら、保留していたストリームをすべて捨てて以後のデータを
    /// 状態機械へ渡さない。
    fn hold_data_stream(&mut self, stream_id: u64) {
        if self.pending_data_streams.len() >= MAX_PENDING_DATA_STREAMS
            && !self.pending_data_streams.contains(&stream_id)
        {
            for held in std::mem::take(&mut self.pending_data_streams) {
                self.ignore_data_stream(held);
            }
        }
        self.data_decoders.remove(&stream_id);
        self.pending_data_streams.insert(stream_id);
    }

    /// 状態機械へ渡さないと確定したストリームを登録する。
    ///
    /// デコーダと受信バイト列を捨て、以降のバイト列は受信経路が読み捨てる。
    /// 保持し続けると `MAX_STREAM_BUFFER_BYTES` に達して受信経路が失敗するため、
    /// 購読と無関係なストリームは早い段階で切り離す。
    fn ignore_data_stream(&mut self, stream_id: u64) {
        self.data_decoders.remove(&stream_id);
        self.data_buffers.remove(stream_id);
        self.pending_data_streams.remove(&stream_id);
        self.ignored_data_streams.insert(stream_id);
    }

    /// データストリームの種別に応じてデコーダを回す。
    ///
    /// ヘッダを受理できなかった subgroup ストリームは保留として扱い、`data_buffers` の
    /// バイト列を残したままにする。保留したストリームの再試行と通常の受信
    /// (`receive_data_stream`) の共通経路である。
    fn receive_buffered_data_stream(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        stream_type: DataStreamType,
    ) -> PyResult<(Vec<DecodedObjectInfo>, Vec<CoreEvent>)> {
        // 購読に紐づかないと確定したストリームは、以後バイト列を読み捨てる
        // (draft-ietf-moq-transport-23 §3.1 (Subscriptions) のフィルタ再適用の結果)。
        if self.ignored_data_streams.contains(&stream_id) {
            self.data_buffers.remove(stream_id);
            return Ok((Vec::new(), self.drain_events(py)?));
        }

        // 種別ごとのデコーダを用意する。fetch ストリームは Request ID を運ぶ
        // FETCH_HEADER が揃うまで作らない
        if !self.data_decoders.contains_key(&stream_id) {
            let buffered = self.data_buffers.get(stream_id).to_vec();
            let Some(decoder) = self.create_data_decoder(stream_type, &buffered)? else {
                // ヘッダの続きを待つ。断片はバッファへ保持したままにする
                return Ok((Vec::new(), self.drain_events(py)?));
            };
            self.data_decoders.insert(stream_id, decoder);
        }

        let buffered = self.data_buffers.get(stream_id).to_vec();
        self.data_buffers.remove(stream_id);

        let mut objects = Vec::new();
        let mut events = Vec::new();
        let stream = DataStreamId(stream_id);
        match self.data_decoders.get_mut(&stream_id) {
            Some(DataStreamDecoder::Subgroup(decoder)) => {
                decoder.push(&buffered);
                if !self.data_headers_decoded.contains(&stream_id)
                    && let Some(header) = decoder.try_decode_header().map_err(runtime_error)?
                {
                    // ヘッダを状態機械が受理したかを確かめる。購読がまだ確定して
                    // いなければデコーダを破棄し、受信バイト列を保持したまま保留する。
                    // 保留したストリームは購読の確定後に回し直す
                    // (draft-ietf-moq-transport-23 §3.1.3 (Track Alias) は、購読が
                    // 確定する前に届いたオブジェクトを未知の Track Alias として
                    // 破棄することを要求していない)。
                    let acceptance = self
                        .session
                        .recv_subgroup_header(stream, &header)
                        .map_err(runtime_error)?;
                    match acceptance {
                        TrackDataAcceptance::Accepted => {}
                        TrackDataAcceptance::UnknownTrackAlias => {
                            // デコーダが受け取ったバイト列を保持し直してから破棄する。
                            // 再試行はこのバイト列からデコーダを作り直して回す
                            self.data_buffers.push(stream_id, &buffered)?;
                            self.hold_data_stream(stream_id);
                            events.extend(self.drain_events(py)?);
                            return Ok((objects, events));
                        }
                        TrackDataAcceptance::FilteredOut => {
                            // 購読は確定しているがフィルタで落ちている。再試行しても
                            // 結果は変わらないため、このストリームは以後読み捨てる
                            self.ignore_data_stream(stream_id);
                            events.extend(self.drain_events(py)?);
                            return Ok((objects, events));
                        }
                        TrackDataAcceptance::Discarded => {
                            // 状態機械が破棄対象として登録済みであり、以降の
                            // オブジェクトは `recv_subgroup_object` が破棄として
                            // 吸収する。そのまま渡す
                        }
                    }
                    // Subgroup ID を持たないモードではヘッダからは決まらない。Zero は 0、
                    // FirstObjectId は最初のオブジェクト ID になるため、ここでは `None`
                    // としてアプリへ渡す
                    // (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
                    let subgroup_id = match header.subgroup_id {
                        SubgroupIdMode::Zero => Some(0),
                        SubgroupIdMode::Explicit(id) => Some(id),
                        SubgroupIdMode::FirstObjectId => None,
                    };
                    self.data_headers.insert(
                        stream_id,
                        DataHeaderInfo {
                            track_alias: header.track_alias,
                            group_id: header.group_id,
                            publisher_priority: header.publisher_priority,
                            subgroup_id,
                        },
                    );
                    self.data_headers_decoded.insert(stream_id);
                }
                // ヘッダが揃うまでオブジェクトはデコードできない
                if !self.data_headers_decoded.contains(&stream_id) {
                    events.extend(self.drain_events(py)?);
                    return Ok((objects, events));
                }
                loop {
                    // ペイロードの到着を待っているオブジェクトを先に処理する。
                    // デコーダがペイロード消費待ちの間は次のオブジェクトを読めない
                    let object = match self.pending_subgroup_objects.remove(&stream_id) {
                        Some(object) => object,
                        None => match decoder.try_decode_object().map_err(runtime_error)? {
                            Some(object) => object,
                            None => break,
                        },
                    };
                    // ペイロードが揃っていない場合は保留して続きの到着を待つ。
                    // payload_length が 0 のオブジェクトはデコーダにペイロードが無い
                    let payload = if object.payload_length == 0 {
                        Vec::new()
                    } else {
                        match decoder.try_read_payload() {
                            Some(payload) => payload,
                            None => {
                                self.pending_subgroup_objects.insert(stream_id, object);
                                break;
                            }
                        }
                    };
                    let acceptance = self
                        .session
                        .recv_subgroup_object(stream, &object)
                        .map_err(runtime_error)?;
                    let acceptance = track_data_acceptance_to_python(acceptance);
                    objects.push((
                        stream_id,
                        object.object_id,
                        object.payload_length,
                        acceptance,
                    ));
                    // Subgroup ID を最初の Object ID として決めるモードでは、最初の
                    // Object を受信した時点で確定する。2 個目以降の Object でも同じ値を
                    // 報告できるよう、ヘッダ情報へ記録する
                    // (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
                    if let Some(info) = self.data_headers.get_mut(&stream_id)
                        && info.subgroup_id.is_none()
                    {
                        info.subgroup_id = Some(object.object_id);
                    }
                    let header = self.data_headers.get(&stream_id).copied();
                    let subgroup_id = header.and_then(|info| info.subgroup_id);
                    events.push(CoreEvent::object(
                        Some(stream_id),
                        ObjectEventParts {
                            object_id: object.object_id,
                            payload,
                            acceptance,
                            track_alias: header.map(|info| info.track_alias),
                            group_id: header.map(|info| info.group_id),
                            status: object.status,
                            properties: object.properties_bytes.clone(),
                            publisher_priority: header.and_then(|info| info.publisher_priority),
                            subgroup_id,
                        },
                    ));
                }
            }
            Some(DataStreamDecoder::Fetch(decoder)) => {
                decoder.push(&buffered);
                if !self.data_headers_decoded.contains(&stream_id)
                    && let Some(header) = decoder.try_decode_header().map_err(runtime_error)?
                {
                    self.session
                        .recv_fetch_header(stream, &header)
                        .map_err(runtime_error)?;
                    self.data_headers_decoded.insert(stream_id);
                    self.fetch_stream_requests
                        .insert(stream_id, header.request_id);
                }
                // ヘッダが揃うまでエントリはデコードできない
                if !self.data_headers_decoded.contains(&stream_id) {
                    events.extend(self.drain_events(py)?);
                    return Ok((objects, events));
                }
                let fetch_request_id = self.fetch_stream_requests.get(&stream_id).copied();
                loop {
                    // ペイロードの到着を待っているエントリを先に処理する。
                    // デコーダがペイロード消費待ちの間は次のエントリを読めない
                    let entry = match self.pending_fetch_entries.remove(&stream_id) {
                        Some(entry) => entry,
                        None => match decoder.try_decode_entry().map_err(runtime_error)? {
                            Some(entry) => entry,
                            None => break,
                        },
                    };
                    // ペイロードが揃っていない場合は保留して続きの到着を待つ。
                    // payload_length が 0 のオブジェクトはデコーダにペイロードが無い
                    let payload = match &entry {
                        DecodedFetchEntry::Object(object) if object.payload_length > 0 => {
                            match decoder.try_read_payload() {
                                Some(payload) => payload,
                                None => {
                                    self.pending_fetch_entries.insert(stream_id, entry);
                                    break;
                                }
                            }
                        }
                        _ => Vec::new(),
                    };
                    self.session
                        .recv_fetch_entry(stream, &entry)
                        .map_err(runtime_error)?;
                    match entry {
                        DecodedFetchEntry::Object(object) => {
                            objects.push((
                                stream_id,
                                object.object_id,
                                object.payload_length,
                                "accepted",
                            ));
                            events.push(CoreEvent {
                                stream_id: Some(stream_id),
                                object_id: Some(object.object_id),
                                group_id: Some(object.group_id),
                                data: Some(payload),
                                acceptance: Some("accepted"),
                                // Object Status は FETCH で運ばれるオブジェクトには無い
                                // (draft-ietf-moq-transport-23 §11.1.1 (Object Status))
                                status: None,
                                // Properties は Flags の bit 0x20 が立つときだけ載る。
                                // subgroup 経路と同じく
                                // `Properties Length (varint) | Properties データ` の形で渡す
                                // (draft-ietf-moq-transport-23 §11.4.1.1 (Flags))
                                properties: object.properties_bytes.clone(),
                                // FETCH のオブジェクトは Subgroup ID と Publisher Priority を
                                // エントリ自身が運ぶ
                                publisher_priority: Some(object.publisher_priority),
                                subgroup_id: Some(object.subgroup_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("object")
                            });
                        }
                        // End of Range はオブジェクトを運ばないが、範囲の終端を通知する
                        DecodedFetchEntry::EndOfNonExistentRange {
                            group_id,
                            object_id,
                        } => {
                            events.push(CoreEvent {
                                group_id: Some(group_id),
                                object_id: Some(object_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("end_of_non_existent_range")
                            });
                        }
                        DecodedFetchEntry::EndOfUnknownRange {
                            group_id,
                            object_id,
                        } => {
                            events.push(CoreEvent {
                                group_id: Some(group_id),
                                object_id: Some(object_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("end_of_unknown_range")
                            });
                        }
                        DecodedFetchEntry::EndOfTimedOutRange {
                            group_id,
                            object_id,
                        } => {
                            events.push(CoreEvent {
                                group_id: Some(group_id),
                                object_id: Some(object_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("end_of_timed_out_range")
                            });
                        }
                        DecodedFetchEntry::EndOfGoneRange {
                            group_id,
                            object_id,
                        } => {
                            events.push(CoreEvent {
                                group_id: Some(group_id),
                                object_id: Some(object_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("end_of_gone_range")
                            });
                        }
                        DecodedFetchEntry::EndOfGroup { group_id } => {
                            events.push(CoreEvent {
                                group_id: Some(group_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("end_of_group")
                            });
                        }
                        DecodedFetchEntry::EndOfTrack { group_id } => {
                            events.push(CoreEvent {
                                group_id: Some(group_id),
                                request_id: fetch_request_id,
                                ..CoreEvent::simple("end_of_track")
                            });
                        }
                    }
                }
            }
            // padding stream はバイト列を読み捨てる
            Some(DataStreamDecoder::Padding) | None => {}
        }

        events.extend(self.drain_events(py)?);
        Ok((objects, events))
    }

    /// 状態機械が発行したイベントをすべて取り出す。
    fn drain_events(&mut self, py: Python<'_>) -> PyResult<Vec<CoreEvent>> {
        self.drain_events_with_data(py, Vec::new())
    }

    /// 状態機械が発行したイベントを取り出す。
    ///
    /// `data` は直前に受信したメッセージのバイト列であり、受信系イベントにのみ付与する。
    fn drain_events_with_data(
        &mut self,
        py: Python<'_>,
        data: Vec<u8>,
    ) -> PyResult<Vec<CoreEvent>> {
        let mut events = Vec::new();
        let mut data = data;
        while let Some(event) = self.session.poll_event() {
            events.push(self.convert_event(py, event, std::mem::take(&mut data))?);
        }
        Ok(events)
    }

    /// `SessionEvent` を Python 側のイベントへ変換する。
    fn convert_event(
        &mut self,
        py: Python<'_>,
        event: SessionEvent,
        data: Vec<u8>,
    ) -> PyResult<CoreEvent> {
        match event {
            SessionEvent::SendControl(message) => {
                let data = message
                    .encode(DEFAULT_MAX_CONTROL_MESSAGE_SIZE)
                    .map_err(runtime_error)?;
                Ok(CoreEvent::send_control(data))
            }
            SessionEvent::SendRequest {
                request_id,
                message,
            } => Ok(CoreEvent::with_message(
                "send_request",
                message_body_to_python(py, &message)?,
                message
                    .encode(DEFAULT_MAX_CONTROL_MESSAGE_SIZE)
                    .map_err(runtime_error)?,
                Some(request_id),
                None,
            )),
            SessionEvent::SendOnStream {
                request_id,
                message,
                fin,
            } => Ok(CoreEvent {
                fin: Some(fin),
                ..CoreEvent::with_message(
                    "send_on_stream",
                    message_body_to_python(py, &message)?,
                    message
                        .encode(DEFAULT_MAX_CONTROL_MESSAGE_SIZE)
                        .map_err(runtime_error)?,
                    Some(request_id),
                    None,
                )
            }),
            SessionEvent::Established => {
                self.established = true;
                Ok(CoreEvent::established())
            }
            SessionEvent::CloseSession(error) => {
                self.established = false;
                self.last_error = Some(format!("{:#x} {}", error.code, error.reason));
                Ok(CoreEvent::close(error.code, &error.reason))
            }
            SessionEvent::PeerClosed(error) => {
                // peer 起点の終了では local の終了コードを transport へ送り返さない。
                // 接続は既に閉じているため、I/O 層はこのイベントで close しない
                self.established = false;
                self.last_error = Some(format!("{:#x} {}", error.code, error.reason));
                Ok(CoreEvent::peer_closed(error.code, &error.reason))
            }
            SessionEvent::RequestOkReceived {
                request_id,
                request_kind,
                track_properties,
                parameters,
            } => {
                let body = PyDict::new(py);
                body.set_item("request_kind", request_kind_to_python(request_kind))?;
                Ok(CoreEvent::with_message(
                    "request_ok",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    Some(message_parameters_to_python(py, &parameters)?),
                )
                .with_track_properties(Some(track_properties_to_python(py, &track_properties)?)))
            }
            SessionEvent::FetchOkReceived {
                request_id,
                end_location,
                expires_ms,
            } => {
                let body = PyDict::new(py);
                body.set_item("expires_ms", expires_ms)?;
                body.set_item(
                    "end_location",
                    (end_location.group_id, end_location.object_id),
                )?;
                Ok(CoreEvent::with_message(
                    "fetch_ok",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::TrackStatusUnsupported {
                request_id,
                unsupported_property_types,
            } => {
                let body = PyDict::new(py);
                body.set_item("unsupported_property_types", unsupported_property_types)?;
                Ok(CoreEvent::with_message(
                    "track_status_unsupported",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::PublishDoneReceived {
                request_id,
                status_code,
                stream_count,
                reason,
            } => {
                let body = PyDict::new(py);
                body.set_item("status_code", status_code)?;
                body.set_item("stream_count", stream_count)?;
                body.set_item("reason", reason.as_str())?;
                Ok(CoreEvent::with_message(
                    "publish_done",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::RequestErrorReceived {
                request_id,
                error_code,
                retry_interval,
                reason,
                error_details,
            } => {
                let body = PyDict::new(py);
                body.set_item("error_code", error_code)?;
                body.set_item("retry_interval", retry_interval)?;
                body.set_item("reason", reason.as_str())?;
                match error_details.redirect() {
                    Some(redirect) => {
                        let value = PyDict::new(py);
                        value.set_item("connect_uri", PyBytes::new(py, &redirect.connect_uri))?;
                        value.set_item(
                            "track_namespace",
                            track_namespace_to_python(py, &redirect.track_namespace)?,
                        )?;
                        value.set_item("track_name", PyBytes::new(py, &redirect.track_name))?;
                        body.set_item("redirect", value)?;
                    }
                    None => body.set_item("redirect", py.None())?,
                }
                Ok(CoreEvent::with_message(
                    "request_error",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::RequestUpdateReceived {
                request_id,
                parameters,
            } => Ok(CoreEvent::with_message(
                "request_update",
                PyDict::new(py).unbind(),
                data.clone(),
                Some(request_id),
                Some(message_parameters_to_python(py, &parameters)?),
            )),
            SessionEvent::PublishStateNotifyReceived {
                request_id,
                parameters,
            } => Ok(CoreEvent::with_message(
                "publish_state_notify",
                PyDict::new(py).unbind(),
                data.clone(),
                Some(request_id),
                Some(message_parameters_to_python(py, &parameters)?),
            )),
            // namespace の発見・告知機構。状態機械はこれらの要求を自動で拒否しないため、
            // アプリが REQUEST_OK / REQUEST_ERROR で応答する
            // (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) /
            // §9.14 (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS))。
            SessionEvent::PublishNamespaceReceived {
                request_id,
                track_namespace,
                parameters,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                Ok(CoreEvent::with_message(
                    "publish_namespace",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    Some(message_parameters_to_python(py, &parameters)?),
                ))
            }
            SessionEvent::SubscribeNamespaceReceived {
                request_id,
                track_namespace,
                parameters,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                Ok(CoreEvent::with_message(
                    "subscribe_namespace",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    Some(message_parameters_to_python(py, &parameters)?),
                ))
            }
            SessionEvent::SubscribeTracksReceived {
                request_id,
                track_namespace,
                parameters,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                Ok(CoreEvent::with_message(
                    "subscribe_tracks",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    Some(message_parameters_to_python(py, &parameters)?),
                ))
            }
            // peer からの REQUEST_UPDATE を適用して SUBSCRIBE_TRACKS の内容が変わった。
            // moqt-py は namespace の発見・告知機構を実装しないため購読を成立させないが、
            // 状態機械が発行するイベントは欠落させずにそのまま Python へ渡す。
            SessionEvent::SubscribeTracksUpdated {
                request_id,
                track_namespace,
                parameters,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                Ok(CoreEvent::with_message(
                    "subscribe_tracks_updated",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    Some(message_parameters_to_python(py, &parameters)?),
                ))
            }
            // SUBSCRIBE_TRACKS が終了した。終了した request へ送るメッセージは無くなるため、
            // 終了の通知としてそのまま Python へ渡す。
            SessionEvent::SubscribeTracksTerminated { request_id } => Ok(CoreEvent::with_message(
                "subscribe_tracks_terminated",
                PyDict::new(py).unbind(),
                data.clone(),
                Some(request_id),
                None,
            )),
            // NAMESPACE / NAMESPACE_DONE / PUBLISH_SKIPPED は
            // SUBSCRIBE_NAMESPACE / SUBSCRIBE_TRACKS の応答 stream で届く。
            // `track_namespace` は要求の prefix と受信した suffix を結合した完全な名前である
            // (draft-ietf-moq-transport-23 §9.15 (NAMESPACE) / §9.16 (NAMESPACE_DONE) /
            // §9.18 (PUBLISH_SKIPPED))。
            SessionEvent::NamespaceReceived {
                request_id,
                track_namespace,
                parameters,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                Ok(CoreEvent::with_message(
                    "namespace",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    Some(message_parameters_to_python(py, &parameters)?),
                ))
            }
            SessionEvent::NamespaceDoneReceived {
                request_id,
                track_namespace,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                Ok(CoreEvent::with_message(
                    "namespace_done",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::PublishSkippedReceived {
                request_id,
                track_namespace,
                track_name,
            } => {
                let body = PyDict::new(py);
                body.set_item(
                    "track_namespace",
                    track_namespace_to_python(py, &track_namespace)?,
                )?;
                body.set_item("track_name", PyBytes::new(py, &track_name))?;
                Ok(CoreEvent::with_message(
                    "publish_skipped",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::RequestTerminated {
                request_id,
                kind,
                reason,
            } => {
                let body = PyDict::new(py);
                body.set_item("request_kind", request_kind_to_python(kind))?;
                body.set_item("reason", termination_reason_to_python(py, &reason)?)?;
                Ok(CoreEvent::with_message(
                    "request_terminated",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::GoawayReceived {
                new_session_uri,
                timeout,
                on_request_stream,
            } => {
                let body = PyDict::new(py);
                body.set_item("new_session_uri", PyBytes::new(py, &new_session_uri))?;
                body.set_item("timeout", timeout)?;
                Ok(CoreEvent::with_message(
                    "goaway",
                    body.unbind(),
                    data.clone(),
                    on_request_stream,
                    None,
                ))
            }
            SessionEvent::SendPaddingStream { length } => {
                let body = PyDict::new(py);
                body.set_item("length", length)?;
                Ok(CoreEvent::with_message(
                    "send_padding_stream",
                    body.unbind(),
                    data.clone(),
                    None,
                    None,
                ))
            }
            SessionEvent::SendPaddingDatagram { length } => {
                let body = PyDict::new(py);
                body.set_item("length", length)?;
                Ok(CoreEvent::with_message(
                    "send_padding_datagram",
                    body.unbind(),
                    data.clone(),
                    None,
                    None,
                ))
            }
            SessionEvent::ResetDataStream {
                stream_id,
                error_code,
                reliable_size,
                tracking,
            } => {
                // `tracking` は状態機械が reset 後も stream を追跡するかを表す。
                // I/O 層の操作はどちらも同じ RESET_STREAM であり、E2E テストが
                // 配送 timeout の reset と cancel の reset を区別できるよう公開する。
                let body = PyDict::new(py);
                body.set_item(
                    "tracking",
                    match tracking {
                        ResetTracking::Removed => "removed",
                        ResetTracking::Retained => "retained",
                    },
                )?;
                Ok(CoreEvent {
                    stream_id: Some(stream_id.0),
                    code: Some(error_code),
                    reliable_size,
                    ..CoreEvent::with_message(
                        "reset_data_stream",
                        body.unbind(),
                        data.clone(),
                        None,
                        None,
                    )
                })
            }
            SessionEvent::OpenFillFetchStream {
                request_id,
                subscription_request_id,
                start,
                end,
                group_order,
                has_range_filters,
            } => {
                // fill range は開設時点の Largest Object まで解決済みである。開いた範囲を
                // E2E テストから観測できるよう、イベント本体へ載せる。GROUP_ORDER と
                // Range Filters も状態機械が解決した実効値であり、fill fetch stream の
                // 応答を解釈するために必要になるため合わせて載せる
                let body = PyDict::new(py);
                body.set_item("subscription_request_id", subscription_request_id)?;
                body.set_item("start", (start.group_id, start.object_id))?;
                body.set_item("end", (end.group_id, end.object_id))?;
                body.set_item("group_order", group_order)?;
                body.set_item("has_range_filters", has_range_filters)?;
                Ok(CoreEvent::with_message(
                    "open_fill_fetch_stream",
                    body.unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                ))
            }
            SessionEvent::ResetRequestStream {
                request_id,
                error_code,
            } => Ok(CoreEvent {
                code: Some(error_code),
                ..CoreEvent::with_message(
                    "reset_request_stream",
                    PyDict::new(py).unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                )
            }),
            SessionEvent::StopSendingDataStream {
                stream_id,
                error_code,
            } => Ok(CoreEvent {
                stream_id: Some(stream_id.0),
                code: Some(error_code),
                ..CoreEvent::simple("stop_sending_data_stream")
            }),
            SessionEvent::StopSendingRequestStream {
                request_id,
                error_code,
            } => Ok(CoreEvent {
                code: Some(error_code),
                ..CoreEvent::with_message(
                    "stop_sending_request_stream",
                    PyDict::new(py).unbind(),
                    data.clone(),
                    Some(request_id),
                    None,
                )
            }),
            SessionEvent::FinishRequestStream { request_id } => Ok(CoreEvent::with_message(
                "finish_request_stream",
                PyDict::new(py).unbind(),
                data.clone(),
                Some(request_id),
                None,
            )),
            // 自側が送った GOAWAY の drain が完了したことを通知する。セッションを閉じるかは
            // アプリの判断であるため、I/O 層の処理は持たない
            // (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration))。
            SessionEvent::GoawayDrainReady => Ok(CoreEvent::simple("goaway_drain_ready")),
        }
    }
}

/// 受信したオブジェクト 1 件の情報。
///
/// `(stream_id, object_id, payload_length, 受理結果)` の組である。
type DecodedObjectInfo = (u64, u64, u64, &'static str);

/// `RequestStreamEnd` を組み立てる。
///
/// `reset` は終端が RESET_STREAM か FIN かを表す。`error_code` から推測しないのは、
/// WebTransport over HTTP/3 が「アプリケーションエラーコード無しのリセット」を
/// `error_code` 無しで通知するためである
/// (draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams))。この節番号・規則は
/// draft 由来であり将来 draft 改版で変わる可能性がある。
///
/// `reset` が真のときの `error_code` の `None` は「アプリケーションエラーコード無し」
/// を表す。偽のときは FIN でありコードも reliable size も持てないため、指定すると
/// `ValueError` になる。
fn request_stream_end(
    reset: bool,
    error_code: Option<u64>,
    reliable_size: Option<u64>,
) -> PyResult<RequestStreamEnd> {
    if !reset {
        if error_code.is_some() || reliable_size.is_some() {
            return Err(PyValueError::new_err(
                "error_code and reliable_size are only valid when reset is true",
            ));
        }
        return Ok(RequestStreamEnd::Fin);
    }
    Ok(RequestStreamEnd::Reset {
        error_code,
        reliable_size,
    })
}

#[pymethods]
impl CoreSession {
    /// client role の MOQT Session を作成する。
    ///
    /// `setup_options` は Setup Option Type をキーにした辞書である。偶数型は `int`、
    /// 奇数型は `bytes`、AUTHORIZATION_TOKEN は Token の辞書またはそのリストを渡す。
    /// MOQT_IMPLEMENTATION は `implementation` 引数が担うため指定できない
    /// (draft-ietf-moq-transport-23 §16.4 (Setup Options))。
    ///
    /// `transport` は `moqt.moq.Transport` の値である。QUIC 直接接続と QMux では
    /// AUTHORITY と PATH を SETUP に載せ、WebTransport では載せてはならない
    /// (draft-ietf-moq-transport-23 §9.1.1 (AUTHORITY) / §9.1.2 (PATH))。
    /// QMux 上の MOQT は individual draft で扱われる
    /// (draft-nandakumar-moq-qmux-moqt-00 §4.1 (Stream Mapping))。
    #[staticmethod]
    #[pyo3(signature = (implementation="moqt-py", setup_options=None, transport="wt-h3"))]
    fn client(
        implementation: &str,
        setup_options: Option<&Bound<'_, PyDict>>,
        transport: &str,
    ) -> PyResult<Self> {
        Self::new(true, implementation, setup_options, transport)
    }

    /// server role の MOQT Session を作成する。
    ///
    /// 引数の意味は `client` と同じである。
    #[staticmethod]
    #[pyo3(signature = (implementation="moqt-py", setup_options=None, transport="wt-h3"))]
    fn server(
        implementation: &str,
        setup_options: Option<&Bound<'_, PyDict>>,
        transport: &str,
    ) -> PyResult<Self> {
        Self::new(false, implementation, setup_options, transport)
    }

    /// peer が SETUP で宣言した Setup Option を返す。
    ///
    /// キーは Setup Option Type、値は偶数型なら `int`、奇数型なら `bytes` である。
    /// AUTHORIZATION_TOKEN は Token の辞書のリストになる。SETUP を受信していない
    /// 場合は空の辞書を返す。
    /// (draft-ietf-moq-transport-23 §9.1 (SETUP) / §16.4 (Setup Options))
    fn peer_setup_options(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        match &self.peer_setup_options {
            Some(options) => setup_options_to_python(py, options),
            None => Ok(PyDict::new(py).unbind()),
        }
    }

    /// 自側制御ストリームの SETUP メッセージを返す。
    ///
    /// 先頭 varint は SETUP メッセージの Type 0x2F00 であり、単方向ストリームの
    /// 種別を兼ねる (draft-ietf-moq-transport-23 §6.4.1 / §9.1)。ストリーム種別用の
    /// varint を別に前置しない。
    fn start(&mut self, py: Python<'_>) -> PyResult<Py<PyBytes>> {
        if self.started {
            return Err(PyRuntimeError::new_err("session has already started"));
        }

        let message = match self.session.poll_event() {
            Some(SessionEvent::SendControl(ControlMessage::Setup(setup))) => {
                ControlMessage::Setup(setup)
            }
            Some(other) => {
                return Err(PyRuntimeError::new_err(format!(
                    "expected initial SETUP event, got {other:?}"
                )));
            }
            None => return Err(PyRuntimeError::new_err("initial SETUP event is missing")),
        };
        let data = message
            .encode(DEFAULT_MAX_CONTROL_MESSAGE_SIZE)
            .map_err(runtime_error)?;
        self.started = true;
        Ok(PyBytes::new(py, &data).unbind())
    }

    /// peer 制御ストリームの断片を投入し、発生したイベントを返す。
    fn receive_control(&mut self, py: Python<'_>, data: &[u8]) -> PyResult<Vec<CoreEvent>> {
        if !self.started {
            return Err(PyRuntimeError::new_err("session has not started"));
        }

        self.control_decoder.push(data);
        // 制御ストリームの先頭 varint は SETUP メッセージの Type であり、単方向
        // ストリームの種別を兼ねる (draft-ietf-moq-transport-23 §6.4.1 / §9.1)。
        // 先頭から SETUP を含む制御メッセージ列としてデコードする。
        while let Some(message) = self
            .control_decoder
            .try_decode_message()
            .map_err(runtime_error)?
        {
            // peer の SETUP は状態機械がそのままは保持しないため、Python から
            // 参照できるよう受信時に控える (draft-ietf-moq-transport-23 §9.1 (SETUP))
            if let ControlMessage::Setup(setup) = &message {
                self.peer_setup_options = Some(setup.options.clone());
            }
            if let Err(error) = self.session.recv_control(message) {
                return Err(runtime_error(error));
            }
        }

        self.drain_events(py)
    }

    /// peer 制御ストリームが終端したことを通知する。
    ///
    /// `reset` が真の場合は RESET_STREAM、偽の場合は FIN として扱う。`error_code` から
    /// 終端の種類を推測しない。`reset` が真で `error_code` が `None` の場合は
    /// 「アプリケーションエラーコード無しのリセット」である
    /// (draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams))。
    #[pyo3(signature = (reset=false, error_code=None))]
    fn receive_control_stream_closed(
        &mut self,
        py: Python<'_>,
        reset: bool,
        error_code: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        let end = request_stream_end(reset, error_code, None)?;
        self.session
            .recv_control_stream_closed(end)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 自側が開始した request stream を登録する。
    ///
    /// MOQT の応答メッセージはワイヤに Request ID を含まないため、Python 側が
    /// `send_request` イベントでストリームを開いた直後にこの対応を登録する。
    fn register_local_request_stream(&mut self, stream_id: u64, request_id: u64) {
        self.request_streams
            .insert(stream_id, RequestStreamRole::Local { request_id });
    }

    /// request stream の断片を投入し、発生したイベントを返す。
    ///
    /// `role` はストリームをどちら側が開始したかを表す。
    ///
    /// - `"local"`: 自側が開始した request への応答である
    /// - `"peer"`: peer が開始した request である
    ///
    /// 応答メッセージはワイヤに Request ID を含まないため、この区別は I/O 層
    /// (Python 側) が保持する。
    #[pyo3(signature = (stream_id, data, role="local"))]
    fn receive_request_stream(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        data: &[u8],
        role: &str,
    ) -> PyResult<Vec<CoreEvent>> {
        self.request_buffers.push(stream_id, data)?;

        let mut events = Vec::new();
        while let Some((message, consumed)) =
            decode_control_message(self.request_buffers.get(stream_id)).map_err(runtime_error)?
        {
            // 受信したメッセージはそのまま中継できるよう生バイト列も保持する
            let raw = self.request_buffers.get(stream_id)[..consumed].to_vec();
            self.request_buffers.consume(stream_id, consumed);
            match role {
                "peer" => {
                    if self.request_streams.contains_key(&stream_id) {
                        // 2 通目以降は既存 request へのメッセージとして処理する。
                        //
                        // REQUEST_UPDATE は独立した Request ID を消費するため、wire の
                        // Request ID は対象 request のものと一致しない。対象 request は
                        // 「同じ bidi stream 上で送る」ことで識別されるため、ストリームに
                        // 紐付けた Request ID を状態機械へ渡す
                        // (draft-ietf-moq-transport-23 §6.4.2.1 (Request ID) / §9.5 (REQUEST_UPDATE))。
                        let stream_request_id = match self.request_streams.get(&stream_id) {
                            Some(RequestStreamRole::Peer { request_id }) => *request_id,
                            _ => message_request_id(&message).ok_or_else(|| {
                                PyValueError::new_err(format!(
                                    "request stream {stream_id} carries a message without a request id"
                                ))
                            })?,
                        };
                        self.session
                            .recv_stream_message(stream_request_id, message)
                            .map_err(runtime_error)?;
                    } else {
                        // 最初のメッセージは状態機械がイベントを発行しないため、
                        // ここで Python 側へ渡す。namespace の発見・告知機構の request だけは
                        // 状態機械も *Received イベントを発行するため、同じ request を 2 回
                        // 通知しないよう、状態機械側のイベントは捨てる
                        // (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) /
                        // §9.14 (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS))。
                        let kind = message_kind(&message);
                        let body = message_body_to_python(py, &message)?;
                        let request_id = message_request_id(&message);
                        let namespace_request = is_namespace_request(&message);
                        self.session.recv_request(message).map_err(runtime_error)?;
                        // ストリームの終端を状態機械へ通知するときに Request ID が要るため、
                        // 最初のメッセージが運んだ値を保持する
                        let stream_request_id = request_id.ok_or_else(|| {
                            PyValueError::new_err(format!(
                                "request stream {stream_id} carries a message without a request id"
                            ))
                        })?;
                        self.request_streams.insert(
                            stream_id,
                            RequestStreamRole::Peer {
                                request_id: stream_request_id,
                            },
                        );
                        events.push(
                            CoreEvent::with_message(kind, body, raw.clone(), request_id, None)
                                .with_track_properties(decode_track_properties_data(
                                    py,
                                    self.request_buffers.get(stream_id),
                                )?)
                                .on_stream(stream_id),
                        );
                        for event in self.drain_events_with_data(py, raw)? {
                            // namespace request の *Received イベントは、上で積んだ
                            // メッセージイベントと同じ request を表す
                            if namespace_request
                                && matches!(
                                    event.kind,
                                    "publish_namespace"
                                        | "subscribe_namespace"
                                        | "subscribe_tracks"
                                )
                            {
                                continue;
                            }
                            events.push(event);
                        }
                        continue;
                    }
                }
                _ => {
                    let request_id = match self.request_streams.get(&stream_id) {
                        Some(RequestStreamRole::Local { request_id }) => *request_id,
                        _ => message_request_id(&message).ok_or_else(|| {
                            PyValueError::new_err(format!(
                                "response on stream {stream_id} has no known request id"
                            ))
                        })?,
                    };
                    if let Err(error) = self.session.recv_stream_message(request_id, message) {
                        return Err(runtime_error(error));
                    }
                }
            }
            // 受信した生バイト列を `message_data` として応答イベントへ載せ、
            // そのまま peer へ中継できるようにする
            events.extend(self.drain_events_with_data(py, raw)?);
        }

        Ok(events)
    }

    /// peer の request stream が終端したことを通知する。
    ///
    /// `reset` が真の場合は RESET_STREAM、偽の場合は FIN として扱う。`error_code` から
    /// 終端の種類を推測しない。`reset` が真で `error_code` が `None` の場合は
    /// 「アプリケーションエラーコード無しのリセット」である
    /// (draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams))。
    /// 同じストリームの 2 回目以降の終端通知は無視する。
    #[pyo3(signature = (stream_id, reset=false, error_code=None, reliable_size=None))]
    fn receive_request_stream_closed(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        reset: bool,
        error_code: Option<u64>,
        reliable_size: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        // 引数の検証は状態を変える前に行う。不正な組み合わせで呼ばれたときに
        // ストリームの対応だけが消えた状態を残さない
        let end = request_stream_end(reset, error_code, reliable_size)?;
        self.request_buffers.remove(stream_id);
        // 状態機械は Request ID で request を識別する。ストリーム ID をそのまま渡すと
        // 未知の Request ID として PROTOCOL_VIOLATION になる
        let Some(role) = self.request_streams.remove(&stream_id) else {
            // 自側が把握していないストリームの終端は状態機械も知らないため通知しない
            return self.drain_events(py);
        };
        let request_id = match role {
            RequestStreamRole::Local { request_id } | RequestStreamRole::Peer { request_id } => {
                request_id
            }
        };

        self.session
            .recv_request_stream_closed(request_id, end)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// peer の data stream の断片を投入し、発生したイベントを返す。
    ///
    /// 最初の断片に含まれる stream type を状態機械へ通知し、種別に応じたデコーダで
    /// ヘッダとオブジェクトをデコードする。オブジェクトのペイロードはイベントの
    /// `data` にそのまま入る。
    ///
    /// 返り値は `(オブジェクトの受理結果, イベント列)` の組である。受理結果は
    /// デコードしたオブジェクトごとに `(stream_id, object_id, payload_length, 受理結果)`
    /// を並べたリストである。
    #[pyo3(signature = (stream_id, data, stream_type=None))]
    fn receive_data_stream(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        data: &[u8],
        stream_type: Option<u64>,
    ) -> PyResult<(Vec<DecodedObjectInfo>, Vec<CoreEvent>)> {
        // 最初の断片に含まれる stream type を状態機械へ通知する。
        // stream type の varint は I/O 層が取り除き、種別だけを渡す
        let stream_type = self.notify_data_stream_type(stream_id, stream_type)?;

        // 購読と無関係なストリームが上限まで届いた場合は、例外ではなく破棄で扱う。
        // 受信経路の例外は I/O 層まで伝播して接続を失敗させる。デコーダを持たない
        // ストリームだけがここへ到達しうる (ヘッダが揃わないまま肥大した場合)
        if !self.data_buffers.fits(stream_id, data) {
            self.ignore_data_stream(stream_id);
            return Ok((Vec::new(), self.drain_events(py)?));
        }
        self.data_buffers.push(stream_id, data)?;
        self.receive_buffered_data_stream(py, stream_id, stream_type)
    }

    /// 受信中の fetch ストリームの Request ID を返す。
    ///
    /// FETCH_HEADER を受理した fetch ストリームだけが値を持つ。fill fetch stream では
    /// 起因した subscription の Request ID になる。fetch データストリームの終端で
    /// 状態機械はイベントを発行しないため、アプリが終了を観測するために使う
    /// (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
    fn fetch_stream_request_id(&self, stream_id: u64) -> Option<u64> {
        self.fetch_stream_requests.get(&stream_id).copied()
    }

    /// peer の data stream が終端したことを通知する。
    ///
    /// `reset` が真の場合は RESET_STREAM、偽の場合は FIN として扱う。`error_code` から
    /// 終端の種類を推測しない。`reset` が真で `error_code` が `None` の場合は
    /// 「アプリケーションエラーコード無しのリセット」である
    /// (draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams))。
    #[pyo3(signature = (stream_id, reset=false, error_code=None, reliable_size=None))]
    fn receive_data_stream_closed(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        reset: bool,
        error_code: Option<u64>,
        reliable_size: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        // 引数の検証は状態を変える前に行う。不正な組み合わせで呼ばれたときに
        // デコーダだけが破棄された状態を残さない
        let end = request_stream_end(reset, error_code, reliable_size)?;
        // デコーダは終端処理で破棄する。FIN の場合はオブジェクトのシリアライズ途中で
        // 終わっていないかも併せて検査する
        let unfinished = self.take_mid_object_fin(stream_id);
        let mid_object_fin = unfinished && !reset;
        self.data_buffers.remove(stream_id);
        self.data_headers.remove(&stream_id);
        self.pending_subgroup_objects.remove(&stream_id);
        self.pending_fetch_entries.remove(&stream_id);
        self.data_stream_types.remove(&stream_id);
        self.data_headers_decoded.remove(&stream_id);
        self.fetch_stream_requests.remove(&stream_id);
        // 保留や無視の対象だったストリームは終端したため、保持している状態を捨てる。
        // 終端したストリームを再試行すると状態機械が未知の stream id として失敗する
        self.pending_data_streams.remove(&stream_id);
        self.ignored_data_streams.remove(&stream_id);

        self.session
            .recv_data_stream_closed(DataStreamId(stream_id), end)
            .map_err(runtime_error)?;

        if mid_object_fin {
            // オブジェクトのシリアライズ途中での FIN はプロトコル違反である。状態機械へ
            // 報告してセッションを閉じる。`report_mid_object_fin` は呼び出し自体が
            // セッションを閉じる判断であり、返るエラーは期待どおりの結果である。
            // 閉じるイベントは `drain_events` が取り出す
            // (draft-ietf-moq-transport-23 §11.3 (Subgroup Streams))。
            let _ = self.session.report_mid_object_fin(DataStreamId(stream_id));
        }
        self.drain_events(py)
    }

    /// 購読が確定する前に届いたデータストリームを再試行する。
    ///
    /// ヘッダを受理できずに保留したストリームを購読の確定後に回し直し、発生した
    /// イベントを返す。購読を登録した直後と定期処理から呼ぶ。保留がなければ
    /// 空のリストを返す。
    fn retry_pending_data_streams(&mut self, py: Python<'_>) -> PyResult<Vec<CoreEvent>> {
        retry_held_data_streams(self, py)
    }

    /// 状態機械が積んだイベントを取り出す。
    ///
    /// 受信系の API がエラーを返した場合でも、購読単位の cancel (Malformed Track) の
    /// イベントは状態機械に積まれている。I/O 層はエラーを受け取ったあとに本 API を呼び、
    /// 取り残しを回収する。イベントが無ければ空のリストを返す。
    fn drain_pending_events(&mut self, py: Python<'_>) -> PyResult<Vec<CoreEvent>> {
        self.drain_events(py)
    }

    /// peer のデータグラムを投入し、発生したイベントを返す。
    ///
    /// オブジェクトを受理した場合は、その内容を `object` イベントとして返す。
    fn receive_datagram(&mut self, py: Python<'_>, data: &[u8]) -> PyResult<Vec<CoreEvent>> {
        let acceptance = self.session.recv_datagram(data).map_err(runtime_error)?;
        let mut events = self.drain_events(py)?;
        if let DatagramAcceptance::Object(acceptance) = acceptance {
            let acceptance = track_data_acceptance_to_python(acceptance);
            if acceptance == "accepted" {
                // 受理したデータグラムを復号し、ペイロードと Properties を取り出す
                let (datagram, consumed) = ObjectDatagram::decode(data).map_err(runtime_error)?;
                let payload = data[consumed..].to_vec();
                events.insert(
                    0,
                    CoreEvent::object(
                        None,
                        ObjectEventParts {
                            object_id: datagram.object_id,
                            payload,
                            acceptance,
                            track_alias: Some(datagram.track_alias),
                            group_id: Some(datagram.group_id),
                            status: datagram.status,
                            properties: datagram.properties_data.clone(),
                            // データグラムは subgroup ヘッダを持たないため Subgroup ID は入らない。
                            // Publisher Priority は Type Flags の DEFAULT_PRIORITY bit が
                            // 立っていれば `None`、立っていなければ明示値が入る
                            // (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
                            // draft 由来の値であり、将来の改訂で変更される可能性がある
                            publisher_priority: datagram.publisher_priority,
                            subgroup_id: None,
                        },
                    ),
                );
            } else {
                events.insert(0, CoreEvent::simple(acceptance));
            }
        }
        Ok(events)
    }

    /// 状態機械が通知した直近のエラー理由を返す。
    ///
    /// プロトコル違反の切り分けに使う診断用の値である。
    #[getter]
    fn last_error(&self) -> Option<&str> {
        self.last_error.as_deref()
    }

    /// SETUP 交換が完了しているかを返す。
    #[getter]
    fn established(&self) -> bool {
        self.established
    }

    /// 現在のセッション状態を返す。
    fn state(&self) -> &'static str {
        match self.session.state() {
            SessionState::LocalSetupSent => "local_setup_sent",
            SessionState::Established => "established",
            SessionState::Closing => "closing",
            SessionState::Closed => "closed",
        }
    }

    /// 自側の役割を返す。
    fn role(&self) -> &'static str {
        match self.session.role() {
            shiguredo_moqt::session::types::Role::Client => "client",
            shiguredo_moqt::session::types::Role::Server => "server",
        }
    }

    /// peer が SETUP で宣言した MAX_AUTH_TOKEN_CACHE_SIZE を返す。
    ///
    /// 宣言が無い場合は 0 を返す。SETUP で受け取った値はキャッシュせず、状態機械から
    /// 都度取得する
    /// (draft-ietf-moq-transport-23 §9.1.3 (MAX_AUTH_TOKEN_CACHE_SIZE))。
    /// draft 由来の値であり、将来の改訂で変更される可能性がある。
    #[getter]
    fn peer_max_auth_token_cache_size(&self) -> u64 {
        self.session.peer_max_auth_token_cache_size()
    }

    /// キャンセル済み peer publisher alias の保持期間 (ms) を返す。
    ///
    /// draft-ietf-moq-transport-23 §3.1.3 (Track Alias) の SHOULD に対応する保持期間であり、
    /// draft 由来の値であるため将来の改訂で変更される可能性がある。
    #[getter]
    fn peer_alias_retention_ms(&self) -> u64 {
        self.session.peer_alias_retention_ms()
    }

    /// キャンセル済み peer publisher alias の保持期間 (ms) を設定する。
    ///
    /// 0 を設定すると保持は実質無効になる。既に登録済みの保持期限は変わらない。
    fn set_peer_alias_retention_ms(&mut self, retention_ms: u64) {
        self.session.set_peer_alias_retention_ms(retention_ms);
    }

    /// 制御メッセージの応答待ちタイムアウト (ms) を返す。
    ///
    /// 無効の場合は `None` を返す
    /// (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    /// draft 由来の値であり、将来の改訂で変更される可能性がある。
    #[getter]
    fn control_message_timeout_ms(&self) -> Option<u64> {
        self.session.control_message_timeout_ms()
    }

    /// データストリームの停止を検出するタイムアウト (ms) を返す。
    ///
    /// 無効の場合は `None` を返す
    /// (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    /// draft 由来の値であり、将来の改訂で変更される可能性がある。
    #[getter]
    fn data_stream_timeout_ms(&self) -> Option<u64> {
        self.session.data_stream_timeout_ms()
    }

    /// GOAWAY の drain を妨げている request を返す。
    ///
    /// 自側が GOAWAY を送った後、返る Request ID の request がすべて破棄可能に
    /// なるまで drain は完了しない。キーは
    /// `blocking_subscription_request_ids` / `blocking_fetch_request_ids` /
    /// `blocking_track_status_request_ids` であり、値は Request ID のリストである
    /// (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration) /
    /// §9.2 (GOAWAY))。draft 由来の仕様であり、将来の改訂で変更される可能性がある。
    fn goaway_drain_snapshot(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let snapshot = self.session.goaway_drain_snapshot();
        let dict = PyDict::new(py);
        dict.set_item(
            "blocking_subscription_request_ids",
            snapshot.blocking_subscription_request_ids,
        )?;
        dict.set_item(
            "blocking_fetch_request_ids",
            snapshot.blocking_fetch_request_ids,
        )?;
        dict.set_item(
            "blocking_track_status_request_ids",
            snapshot.blocking_track_status_request_ids,
        )?;
        Ok(dict.unbind())
    }

    /// GOAWAY の drain が完了しているかを返す。
    ///
    /// drain を妨げる request が 1 件も無ければ `True` である
    /// (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration))。
    /// draft 由来の仕様であり、将来の改訂で変更される可能性がある。
    fn goaway_drain_ready(&self) -> bool {
        self.session.goaway_drain_ready()
    }

    /// 指定 subscription で open 中の送信 fill fetch stream 数を返す。
    ///
    /// 1 つの subscription に複数本の fill fetch stream が同時に開くことがある
    /// (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。draft 由来の仕様であり、
    /// 将来の改訂で変更される可能性がある。
    fn open_outgoing_fill_stream_count(&self, request_id: u64) -> u64 {
        // Python の int へは u64 として渡す (既知の小さな本数なので桁落ちは起きない)
        self.session.open_outgoing_fill_stream_count(request_id) as u64
    }

    /// STOP_SENDING を受けて再オープン禁止になった outgoing Subgroup を照会する。
    ///
    /// 戻り値は `(再オープン禁止かどうか, peer が載せたアプリケーションエラーコード)` の
    /// 組である。エラーコードが `None` の場合はコードを解釈できなかったことを表す
    /// (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams) /
    /// §12.5 (Stream Reset Error Codes))。`subgroup_id` を省略した場合は FirstObjectId
    /// モードの未解決 subgroup を表す。draft 由来の仕様であり、将来の改訂で変更される
    /// 可能性がある。
    #[pyo3(signature = (request_id, track_alias, group_id, subgroup_id=None))]
    fn stopped_outgoing_subgroup_error_code(
        &self,
        request_id: u64,
        track_alias: u64,
        group_id: u64,
        subgroup_id: Option<u64>,
    ) -> (bool, Option<u64>) {
        match self.session.stopped_outgoing_subgroup_error_code(
            request_id,
            track_alias,
            group_id,
            subgroup_id,
        ) {
            Some(error_code) => (true, error_code),
            None => (false, None),
        }
    }

    /// 指定 Request ID の subscription の状態を返す。
    ///
    /// 保持していない Request ID の場合は `None` を返す。
    fn subscription(&self, py: Python<'_>, request_id: u64) -> PyResult<Option<Py<PyDict>>> {
        self.session
            .subscription(request_id)
            .map(|subscription| subscription_to_python(py, subscription))
            .transpose()
    }

    /// 自側が保持する全 subscription の状態を Request ID をキーにした辞書で返す。
    fn subscriptions(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let dict = PyDict::new(py);
        for subscription in self.session.subscriptions() {
            dict.set_item(
                subscription.request_id,
                subscription_to_python(py, subscription)?,
            )?;
        }
        Ok(dict.unbind())
    }

    /// 指定 Request ID の fetch の状態を返す。
    ///
    /// 保持していない Request ID の場合は `None` を返す。
    fn fetch(&self, py: Python<'_>, request_id: u64) -> PyResult<Option<Py<PyDict>>> {
        self.session
            .fetch(request_id)
            .map(|fetch| fetch_to_python(py, fetch))
            .transpose()
    }

    /// 自側が保持する全 fetch の状態を Request ID をキーにした辞書で返す。
    fn fetches(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let dict = PyDict::new(py);
        for fetch in self.session.fetches() {
            dict.set_item(fetch.request_id, fetch_to_python(py, fetch)?)?;
        }
        Ok(dict.unbind())
    }

    /// 指定 Request ID の TRACK_STATUS の状態を返す。
    ///
    /// 保持していない Request ID の場合は `None` を返す。
    fn track_status_request(
        &self,
        py: Python<'_>,
        request_id: u64,
    ) -> PyResult<Option<Py<PyDict>>> {
        self.session
            .track_status_request(request_id)
            .map(|entry| track_status_to_python(py, entry))
            .transpose()
    }

    /// 自側が保持する全 TRACK_STATUS の状態を Request ID をキーにした辞書で返す。
    fn track_status_requests(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        let dict = PyDict::new(py);
        for entry in self.session.track_status_requests() {
            dict.set_item(entry.request_id, track_status_to_python(py, entry)?)?;
        }
        Ok(dict.unbind())
    }

    /// request_id に対応する subscription の track alias を返す。
    ///
    /// alias は SUBSCRIBE_OK の受信後に確定する。
    fn subscription_track_alias(&self, request_id: u64) -> Option<u64> {
        self.session
            .subscription(request_id)
            .and_then(|subscription| subscription.track_alias)
    }

    /// 回収可能な subscription を破棄する。
    ///
    /// 保留中の PUBLISH_DONE がある場合を含め、破棄できないときは `False` を返す。
    fn forget_subscription(&mut self, request_id: u64) -> bool {
        if self.session.subscription_cleanup_ready(request_id) != Some(true) {
            return false;
        }
        self.session.forget_subscription(request_id).is_some()
    }

    /// 終了済みの fetch を破棄する。
    fn forget_fetch(&mut self, request_id: u64) -> bool {
        self.session.forget_fetch(request_id).is_some()
    }

    /// subscription が破棄可能かを返す。
    ///
    /// PUBLISH_DONE を保留している間は `False`、保持していない Request ID には `None` を返す。
    fn subscription_cleanup_ready(&self, request_id: u64) -> Option<bool> {
        self.session.subscription_cleanup_ready(request_id)
    }

    /// fetch が破棄可能かを返す。
    fn fetch_cleanup_ready(&self, request_id: u64) -> Option<bool> {
        self.session.fetch_cleanup_ready(request_id)
    }

    /// 応答済みの TRACK_STATUS を破棄する。
    ///
    /// 応答 (TRACK_STATUS_OK / REQUEST_ERROR) を受信する前の TRACK_STATUS と、保持して
    /// いない Request ID では破棄しない。応答前に request stream が終端した場合は
    /// REQUEST_ERROR として記録されるため破棄できる
    /// (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。
    fn forget_track_status(&mut self, request_id: u64) -> bool {
        self.session.forget_track_status(request_id).is_some()
    }

    /// 次の request 用 Request ID を予約する。
    fn next_local_request_id(&mut self) -> PyResult<u64> {
        self.session.next_local_request_id().map_err(runtime_error)
    }

    /// セッションを閉じる。
    ///
    /// `reason` は任意の文字列を渡せる。空文字列も受理する。
    #[pyo3(signature = (code, reason="internal error"))]
    fn close(&mut self, py: Python<'_>, code: u64, reason: &str) -> PyResult<Vec<CoreEvent>> {
        self.session.close(code, reason.to_string());
        self.drain_events(py)
    }

    /// peer が transport 層でセッションを終了したことを通知する。
    ///
    /// `peer_closed` イベントを発行してセッションを `closing` にする。transport は既に
    /// 閉じているため、I/O 層はこのイベントで接続を閉じ直さない。`code` は transport が
    /// 通知した値のままであり、既知コードとして扱うかは
    /// `normalize_session_termination_code` で判定する。
    #[pyo3(signature = (code, reason=""))]
    fn recv_session_closed(
        &mut self,
        py: Python<'_>,
        code: u64,
        reason: &str,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session.recv_session_closed(code, reason.to_string());
        self.drain_events(py)
    }

    /// 時間を進めてタイムアウトを判定する。
    fn tick(&mut self, py: Python<'_>, now_ms: u64) -> PyResult<Vec<CoreEvent>> {
        self.session.tick(now_ms);
        self.drain_events(py)
    }

    /// 制御メッセージのタイムアウト (ms) を設定する。
    fn set_control_message_timeout_ms(&mut self, timeout_ms: Option<u64>) {
        self.session.set_control_message_timeout_ms(timeout_ms);
    }

    /// データストリームのタイムアウト (ms) を設定する。
    fn set_data_stream_timeout_ms(&mut self, timeout_ms: Option<u64>) {
        self.session.set_data_stream_timeout_ms(timeout_ms);
    }

    /// GOAWAY を送信する。
    fn send_goaway(
        &mut self,
        py: Python<'_>,
        new_session_uri: Vec<u8>,
        timeout: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_goaway(new_session_uri, timeout)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// request stream 上に GOAWAY を送信する。
    fn send_goaway_on_request_stream(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        new_session_uri: Vec<u8>,
        timeout: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_goaway_on_request_stream(request_id, new_session_uri, timeout)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// SUBSCRIBE を送信する。
    fn send_subscribe(
        &mut self,
        py: Python<'_>,
        namespace: Vec<Vec<u8>>,
        track_name: Vec<u8>,
        parameters: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let namespace = track_namespace_from_python(namespace)?;
        let parameters = message_parameters_from_python(parameters)?;
        self.session
            .send_subscribe(namespace, track_name, parameters)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// PUBLISH を送信する。
    fn send_publish(
        &mut self,
        py: Python<'_>,
        namespace: Vec<Vec<u8>>,
        track_name: Vec<u8>,
        track_alias: u64,
        parameters: &Bound<'_, PyAny>,
        track_properties: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let namespace = track_namespace_from_python(namespace)?;
        let parameters = message_parameters_from_python(parameters)?;
        let track_properties = track_properties_from_python(track_properties)?;
        self.session
            .send_publish(
                namespace,
                track_name,
                track_alias,
                parameters,
                track_properties,
            )
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// SUBSCRIBE_OK を送信する。
    fn send_subscribe_ok(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        track_alias: u64,
        parameters: &Bound<'_, PyAny>,
        track_properties: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let parameters = message_parameters_from_python(parameters)?;
        let track_properties = track_properties_from_python(track_properties)?;
        self.session
            .send_subscribe_ok(request_id, track_alias, parameters, track_properties)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// REQUEST_OK を送信する。
    fn send_request_ok(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        parameters: &Bound<'_, PyAny>,
        track_properties: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let parameters = message_parameters_from_python(parameters)?;
        let track_properties = track_properties_from_python(track_properties)?;
        self.session
            .send_request_ok(request_id, parameters, track_properties)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// REQUEST_ERROR を送信する。
    ///
    /// `redirect` は `(connect_uri, track_namespace, track_name)` のタプルである。
    #[pyo3(signature = (request_id, error_code, retry_interval, reason, redirect=None))]
    #[allow(clippy::type_complexity)]
    fn send_request_error(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        error_code: u64,
        retry_interval: u64,
        reason: &str,
        redirect: Option<(Vec<u8>, Vec<Vec<u8>>, Vec<u8>)>,
    ) -> PyResult<Vec<CoreEvent>> {
        let reason = reason_from_python(reason)?;
        let mut error_details = ErrorDetails::new();
        if let Some((connect_uri, namespace, track_name)) = redirect {
            error_details.push(ErrorDetail::Redirect(Redirect {
                connect_uri,
                track_namespace: track_namespace_from_python(namespace)?,
                track_name,
            }));
        }
        self.session
            .send_request_error(
                request_id,
                error_code,
                retry_interval,
                reason,
                error_details,
            )
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// REQUEST_UPDATE を送信する。
    fn send_request_update(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        parameters: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let parameters = message_parameters_from_python(parameters)?;
        self.session
            .send_request_update(request_id, parameters)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// PUBLISH_STATE_NOTIFY を送信する。
    fn send_publish_state_notify(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        parameters: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let parameters = message_parameters_from_python(parameters)?;
        self.session
            .send_publish_state_notify(request_id, parameters)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// PUBLISH_DONE を送信する。
    fn send_publish_done(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        status_code: u64,
        stream_count: u64,
        reason: &str,
    ) -> PyResult<Vec<CoreEvent>> {
        let reason = reason_from_python(reason)?;
        self.session
            .send_publish_done(request_id, status_code, stream_count, reason)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// FETCH を送信する。
    fn send_fetch(
        &mut self,
        py: Python<'_>,
        namespace: Vec<Vec<u8>>,
        track_name: Vec<u8>,
        parameters: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let namespace = track_namespace_from_python(namespace)?;
        let parameters = message_parameters_from_python(parameters)?;
        self.session
            .send_fetch(namespace, track_name, parameters)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// FETCH_OK を送信する。
    ///
    /// draft-23 では FETCH_OK は REQUEST_OK に統合され、応答範囲の終端は状態機械が
    /// 要求と LARGEST_OBJECT から確定する。アプリは EXPIRES / LARGEST_OBJECT などの
    /// パラメータだけを指定する
    /// (draft-ietf-moq-transport-23 §9.3 (REQUEST_OK) / §3.2 (Fetch))。
    fn send_fetch_ok(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        parameters: &Bound<'_, PyAny>,
        track_properties: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let parameters = message_parameters_from_python(parameters)?;
        let track_properties = track_properties_from_python(track_properties)?;
        self.session
            .send_fetch_ok(request_id, parameters, track_properties)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// TRACK_STATUS を送信する。
    fn send_track_status(
        &mut self,
        py: Python<'_>,
        namespace: Vec<Vec<u8>>,
        track_name: Vec<u8>,
        parameters: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<CoreEvent>> {
        let namespace = track_namespace_from_python(namespace)?;
        let parameters = message_parameters_from_python(parameters)?;
        self.session
            .send_track_status(namespace, track_name, parameters)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// subscription を終了する (subscriber 側の STOP_SENDING)。
    fn stop_sending(&mut self, py: Python<'_>, request_id: u64) -> PyResult<Vec<CoreEvent>> {
        self.session
            .stop_sending(request_id)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// FETCH の STOP_SENDING を送信する。
    fn send_fetch_stop_sending(
        &mut self,
        py: Python<'_>,
        request_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_fetch_stop_sending(request_id)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// FETCH の STOP_SENDING を受信したことを通知する。
    ///
    /// `error_code` は peer が STOP_SENDING に載せたアプリケーションエラーコードであり、
    /// `None` は「アプリケーションエラーコード無し」を表す。状態機械は受理したコードを
    /// FETCH に保持し、cancel の理由として参照できるようにする。
    #[pyo3(signature = (request_id, error_code=None))]
    fn fetch_stop_sending_received(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        error_code: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .fetch_stop_sending_received(request_id, error_code)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 自側が受け持つ subscription の応答を処理する。
    ///
    /// REQUEST_UPDATE に対して PAUSED などを変更する場合に使う。
    fn send_publish_done_for_subscription(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        status_code: u64,
        reason: &str,
    ) -> PyResult<Vec<CoreEvent>> {
        let stream_count = self
            .session
            .subscription(request_id)
            .map_or(0, |subscription| subscription.stream_counts.published_count);
        let reason = reason_from_python(reason)?;
        self.session
            .send_publish_done(request_id, status_code, stream_count, reason)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 送信する subgroup ストリームを登録する。
    ///
    /// 実際のバイト列は Python 側が組み立てるため、ここでは状態機械へ登録だけを行う。
    ///
    /// `subgroup_id_mode` は Subgroup ID のエンコードモードであり、`"zero"` /
    /// `"first_object_id"` / `"explicit"` のいずれかである。Subgroup ID を最初の
    /// Object ID として決めるモードでは `subgroup_id` を渡さない
    /// (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    #[pyo3(signature = (stream_id, request_id, track_alias, group_id, subgroup_id=None, subgroup_id_mode="zero", publisher_priority=None, has_properties=false, end_of_group=false, first_object=false))]
    #[allow(clippy::too_many_arguments)]
    fn send_subgroup_header(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        request_id: u64,
        track_alias: u64,
        group_id: u64,
        subgroup_id: Option<u64>,
        subgroup_id_mode: &str,
        publisher_priority: Option<u8>,
        has_properties: bool,
        end_of_group: bool,
        first_object: bool,
    ) -> PyResult<Vec<CoreEvent>> {
        // モードと Subgroup ID の食い違いは wire と状態機械が食い違う原因になるため、
        // 送信前に拒否する
        let subgroup_id = match subgroup_id_mode {
            "zero" => {
                if subgroup_id.is_some() {
                    return Err(PyValueError::new_err(
                        "subgroup_id must be omitted when subgroup_id_mode is zero",
                    ));
                }
                SubgroupIdMode::Zero
            }
            "first_object_id" => {
                if subgroup_id.is_some() {
                    return Err(PyValueError::new_err(
                        "subgroup_id must be omitted when subgroup_id_mode is first_object_id",
                    ));
                }
                SubgroupIdMode::FirstObjectId
            }
            "explicit" => {
                let Some(id) = subgroup_id else {
                    return Err(PyValueError::new_err(
                        "subgroup_id is required when subgroup_id_mode is explicit",
                    ));
                };
                SubgroupIdMode::Explicit(id)
            }
            other => {
                return Err(PyValueError::new_err(format!(
                    "unknown subgroup_id_mode: {other}"
                )));
            }
        };
        let header = SubgroupHeader {
            track_alias,
            group_id,
            subgroup_id,
            publisher_priority,
            has_properties,
            end_of_group,
            first_object,
        };
        self.session
            .send_subgroup_header(DataStreamId(stream_id), request_id, &header)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// subgroup ストリームへオブジェクトを書き込むことを通知する。
    ///
    /// フィルタで破棄される場合は `False` を返す。その場合 Python 側は
    /// バイト列を送信してはならない。
    #[pyo3(signature = (stream_id, object_id, properties_data=None))]
    fn send_subgroup_object(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        object_id: u64,
        properties_data: Option<Vec<u8>>,
    ) -> PyResult<(bool, Vec<CoreEvent>)> {
        match self.session.send_subgroup_object(
            DataStreamId(stream_id),
            object_id,
            properties_data.as_deref(),
        ) {
            Ok(()) => Ok((true, self.drain_events(py)?)),
            // ローカルのフィルタで破棄する場合はエラーではなく「送らない」指示である
            Err(shiguredo_moqt::session::types::SendRequestError::LocalFilterMismatch) => {
                Ok((false, Vec::new()))
            }
            // 配送 timeout を超えた subgroup Object も送らない。状態機械は先に
            // ResetDataStream (Retained) を積んでいるため、イベントとして渡す
            // (draft-ietf-moq-transport-23 §5.2 (Delivery Timeouts and Data Reliability))。
            Err(shiguredo_moqt::session::types::SendRequestError::LocalSubgroupTimeout) => {
                Ok((false, self.drain_events(py)?))
            }
            Err(error) => Err(runtime_error(error)),
        }
    }

    /// 送信する fetch ストリームを登録する。
    fn send_fetch_header(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        request_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_fetch_header(DataStreamId(stream_id), request_id)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// fetch ストリームへオブジェクトを書き込むことを通知する。
    ///
    /// 書き込む Object の Location は状態機械が要求範囲との照合に使う
    /// (draft-ietf-moq-transport-23 §11.4.1 (Fetch Header) / §3.2 (Fetch))。
    fn send_fetch_object(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        group_id: u64,
        object_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_fetch_object(
                DataStreamId(stream_id),
                &Location {
                    group_id,
                    object_id,
                },
            )
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// fetch ストリームへオブジェクトを書き込むことを、Range Filter の評価に必要な
    /// 文脈付きで通知する。
    ///
    /// `subgroup_id` は Subgroup ID であり、`None` の場合は SUBGROUP_FILTER を評価しない
    /// (datagram と同じ扱い)。`publisher_priority` は PRIORITY_FILTER に、`properties_data`
    /// は OBJECT_PROPERTY_FILTER に使う。`properties_data` は Properties Length を含む
    /// Object Properties の生バイト列である。
    ///
    /// フィルタで破棄される場合は `False` を返す。その場合 Python 側はバイト列を
    /// 送信してはならない。
    #[pyo3(signature = (
        stream_id,
        group_id,
        object_id,
        subgroup_id=None,
        publisher_priority=128,
        properties_data=None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn send_fetch_object_with_context(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        group_id: u64,
        object_id: u64,
        subgroup_id: Option<u64>,
        publisher_priority: u8,
        properties_data: Option<Vec<u8>>,
    ) -> PyResult<(bool, Vec<CoreEvent>)> {
        match self.session.send_fetch_object_with_context(
            DataStreamId(stream_id),
            &Location {
                group_id,
                object_id,
            },
            subgroup_id,
            publisher_priority,
            properties_data.as_deref(),
        ) {
            Ok(()) => Ok((true, self.drain_events(py)?)),
            // ローカルのフィルタで破棄する場合はエラーではなく「送らない」指示である
            Err(shiguredo_moqt::session::types::SendRequestError::LocalFilterMismatch) => {
                Ok((false, Vec::new()))
            }
            Err(error) => Err(runtime_error(error)),
        }
    }

    /// fetch ストリームへ End of Range を書き込むことを通知する。
    ///
    /// End of Range は Object ではないため Location の検証もフィルタ評価も受けない
    /// (draft-ietf-moq-transport-23 §11.4.2 (End of Range))。
    fn send_fetch_end_of_range(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_fetch_end_of_range(DataStreamId(stream_id))
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 送信する fill fetch ストリームを登録する。
    fn send_fill_fetch_header(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        request_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_fill_fetch_header(DataStreamId(stream_id), request_id)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// fetch ストリームを終了する。
    fn send_fetch_data_stream_closed(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_fetch_data_stream_closed(DataStreamId(stream_id))
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 送信済みのデータストリームを終了する。
    ///
    /// `reset` が真の場合は RESET_STREAM、偽の場合は FIN になる。`reset` が真で
    /// `error_code` が `None` の場合はアプリケーションエラーコード無しのリセットに
    /// なる。`reset` が偽のときに `error_code` か `reliable_size` を指定すると
    /// `ValueError` になる。
    #[pyo3(signature = (stream_id, reset=false, error_code=None, reliable_size=None))]
    fn send_data_stream_closed(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        reset: bool,
        error_code: Option<u64>,
        reliable_size: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        let end = request_stream_end(reset, error_code, reliable_size)?;
        self.session
            .send_data_stream_closed(DataStreamId(stream_id), end)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 送信済みのデータストリームを reset する。
    ///
    /// `reliable_size` を渡すと RESET_STREAM_AT になり、先頭 `reliable_size` バイトは
    /// peer へ確実に届ける (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams))。
    /// 省略した場合は RESET_STREAM になり、未達のデータは破棄される。
    #[pyo3(signature = (stream_id, error_code, reliable_size=None))]
    fn reset_outgoing_data_stream(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        error_code: u64,
        reliable_size: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        match reliable_size {
            Some(reliable_size) => self
                .session
                .reset_outgoing_data_stream_at_with_code(
                    DataStreamId(stream_id),
                    reliable_size,
                    Some(error_code),
                )
                .map_err(runtime_error)?,
            None => self
                .session
                .reset_outgoing_data_stream_with_code(DataStreamId(stream_id), error_code)
                .map_err(runtime_error)?,
        }
        self.drain_events(py)
    }

    /// peer が受信ストリームへ STOP_SENDING を送ったことを通知する。
    ///
    /// `error_code` は peer が STOP_SENDING に載せたアプリケーションエラーコードであり、
    /// `None` は「アプリケーションエラーコード無し」を表す。状態機械は受理したコードを
    /// 再オープン禁止の記録と一緒に保持する。
    #[pyo3(signature = (stream_id, error_code=None))]
    fn recv_data_stream_stop_sending(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
        error_code: Option<u64>,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .recv_data_stream_stop_sending(DataStreamId(stream_id), error_code)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// 自側が受信ストリームへ STOP_SENDING を送ったことを通知する。
    fn send_data_stream_stop_sending(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_data_stream_stop_sending(DataStreamId(stream_id))
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// オブジェクトの受信途中でストリームが終端したことを通知する。
    fn report_mid_object_fin(
        &mut self,
        py: Python<'_>,
        stream_id: u64,
    ) -> PyResult<Vec<CoreEvent>> {
        self.session
            .report_mid_object_fin(DataStreamId(stream_id))
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// オブジェクトデータグラムを送信することを通知する。
    ///
    /// フィルタで破棄される場合は `False` を返す。その場合 Python 側は
    /// データグラムを送信してはならない。
    ///
    /// `end_of_group` は END_OF_GROUP bit を立てるかどうかを示す。同じ Group ID で
    /// この Object ID より大きい Object ID の Object が存在しないことを宣言する。
    /// STATUS との同時指定は状態機械がプロトコル違反として拒否する
    /// (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    #[pyo3(signature = (
        request_id,
        group_id,
        object_id,
        properties_data=None,
        status=None,
        end_of_group=false
    ))]
    #[allow(clippy::too_many_arguments)]
    fn send_object_datagram(
        &mut self,
        py: Python<'_>,
        request_id: u64,
        group_id: u64,
        object_id: u64,
        properties_data: Option<Vec<u8>>,
        status: Option<u64>,
        end_of_group: bool,
    ) -> PyResult<(bool, Vec<CoreEvent>)> {
        match self.session.send_object_datagram(
            request_id,
            group_id,
            object_id,
            properties_data,
            status,
            end_of_group,
        ) {
            Ok(()) => Ok((true, self.drain_events(py)?)),
            Err(shiguredo_moqt::session::types::SendRequestError::LocalFilterMismatch) => {
                Ok((false, Vec::new()))
            }
            Err(error) => Err(runtime_error(error)),
        }
    }

    /// パディングストリームの送信を要求する。
    fn send_padding_stream(&mut self, py: Python<'_>, length: u64) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_padding_stream(length)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }

    /// パディングデータグラムの送信を要求する。
    fn send_padding_datagram(&mut self, py: Python<'_>, length: u64) -> PyResult<Vec<CoreEvent>> {
        self.session
            .send_padding_datagram(length)
            .map_err(runtime_error)?;
        self.drain_events(py)
    }
}
