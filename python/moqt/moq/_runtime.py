"""MOQT セッションと WebTransport ストリームを接続する内部ランタイム。

このモジュールは公開 API ではない。`moqt.moq.client` と `moqt.moq.testing.server` が
共通で使うストリーム振り分けとイベント処理をまとめる。

役割分担は次のとおりである。

- `moqt._native` の I/O 層 (`IoClient` / `IoServer`) がストリームとデータグラムの I/O を担当する
- `moqt._native` が MOQT のプロトコル状態機械とメッセージのデコードを担当する
- このランタイムが両者を接続し、ストリーム ID と Request ID の対応を保持する

応答メッセージはワイヤに Request ID を含まないため、ストリームと Request ID の
対応を I/O 層が保持する必要がある (draft-ietf-moq-transport-23 §9.4 (REQUEST_ERROR))。
"""

import asyncio
import contextlib
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from moqt import _native, moqt
from moqt.moq.transport import Transport

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

logger = logging.getLogger(__name__)

# メッセージ本体を表す辞書。キーはメッセージ種別ごとに異なる。
MessageBody = dict[str, object]


class NativeEvent(Protocol):
    """`moqt._native` が返すイベントの構造。

    ネイティブ拡張の型を Python 側で再定義せずに型検査を通すため、
    必要な属性だけを構造として表す。
    """

    @property
    def kind(self) -> str:
        """イベント種別。"""
        ...

    @property
    def data(self) -> bytes | None:
        """制御ストリームへ書き込むバイト列、またはオブジェクトのペイロード。"""
        ...

    @property
    def message_data(self) -> bytes | None:
        """メッセージの生バイト列。"""
        ...

    @property
    def message(self) -> MessageBody | None:
        """メッセージ本体。"""
        ...

    @property
    def parameters(self) -> dict[int, object] | None:
        """メッセージのパラメータ。"""
        ...

    @property
    def track_properties(self) -> dict[int, object] | None:
        """応答メッセージが運ぶ Track Properties。

        型番号をキーにした辞書である。応答が Track Properties を運ばない場合は
        `None` になる
        (draft-ietf-moq-transport-23 §8.4 (Track and Object Properties))。
        """
        ...

    @property
    def request_id(self) -> int | None:
        """対象 request の Request ID。"""
        ...

    @property
    def stream_id(self) -> int | None:
        """対象データストリームの ID。"""
        ...

    @property
    def object_id(self) -> int | None:
        """オブジェクトの Object ID。"""
        ...

    @property
    def group_id(self) -> int | None:
        """オブジェクトの Group ID。"""
        ...

    @property
    def track_alias(self) -> int | None:
        """データストリームの Track Alias。"""
        ...

    @property
    def status(self) -> int | None:
        """オブジェクトの Object Status (ペイロード長 0 の場合のみ)。"""
        ...

    @property
    def properties(self) -> bytes | None:
        """オブジェクトの Properties の生バイト。"""
        ...

    @property
    def publisher_priority(self) -> int | None:
        """データストリームまたはデータグラムが運ぶ Publisher Priority。"""
        ...

    @property
    def subgroup_id(self) -> int | None:
        """オブジェクトを含む subgroup の Subgroup ID。"""
        ...

    @property
    def reliable_size(self) -> int | None:
        """RESET_STREAM の reliable size。"""
        ...

    @property
    def acceptance(self) -> str | None:
        """オブジェクトの受理結果。"""
        ...

    @property
    def code(self) -> int | None:
        """エラーコード。"""
        ...

    @property
    def reason(self) -> str | None:
        """終了理由。"""
        ...

    @property
    def fin(self) -> bool | None:
        """ストリームを FIN するか。"""
        ...


# ストリーム種別とパラメータの既定値はプロトコル層の定義をそのまま使う
SETUP_STREAM_TYPE = moqt.SETUP_STREAM_TYPE
FETCH_HEADER_TYPE = moqt.FETCH_HEADER_TYPE
PADDING_STREAM_TYPE = moqt.PADDING_STREAM_TYPE
PADDING_DATAGRAM_TYPE = moqt.PADDING_DATAGRAM_TYPE
DEFAULT_SUBSCRIBER_PRIORITY = moqt.DEFAULT_SUBSCRIBER_PRIORITY

# セッションのタイムアウト判定間隔 (秒)
TICK_INTERVAL = 0.1

# 購読が確定していない Track Alias 宛てに保持するデータグラムの件数の上限。
#
# 状態機械が SUBSCRIBE_OK を処理して購読を登録するまでの間だけ保持すればよいため、
# 通常は数件に収まる。上限に達するのは、購読が成立しないまま未知の Track Alias の
# データグラムが届き続けている場合だけである。
MAX_PENDING_DATAGRAMS = 256

# 保持したデータグラムの再試行の上限回数。
#
# 定期処理の間隔 (TICK_INTERVAL) だけ待っても購読が確定しないデータグラムは、
# 購読が成立しないまま届いたものである。保持し続けずに破棄する。
MAX_DATAGRAM_RETRY_ATTEMPTS = 64

# Subgroup Header の SUBGROUP_ID_MODE (draft-ietf-moq-transport-23 §11.3.1)。
# `ZERO` は Subgroup ID を 0 に固定し、`FIRST_OBJECT_ID` は最初の Object ID を
# Subgroup ID として使う (Subgroup ID フィールドを送らない分だけ wire が短くなる)。
# `EXPLICIT` は Subgroup ID フィールドを明示的に送る。0b11 は将来のために予約されている。
# 高レベル API から参照できるよう、同じ値の定数を `moqt.moqt` も公開する。
SUBGROUP_ID_MODE_ZERO = "zero"
SUBGROUP_ID_MODE_FIRST_OBJECT_ID = "first_object_id"
SUBGROUP_ID_MODE_EXPLICIT = "explicit"

# GROUP_ORDER パラメータの値 (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter))。
# FETCH 応答の Group ID は差分で表現され、その解決方向がこの値で決まる。省略された
# 要求では Ascending になる (draft-ietf-moq-transport-23 §10.5 (DEFAULT PUBLISHER GROUP ORDER))。
GROUP_ORDER_ASCENDING = 0x01
GROUP_ORDER_DESCENDING = 0x02

# fetch stream の End of Range の種別と Serialization Flags の特殊値
# (draft-ietf-moq-transport-23 §11.4.1 (Fetch Header) Table 8)。
# 値は `Fetch.ranges()` が返す種別と同じ文字列であり、送信と受信で対称になる。
# ストリームの種別
_STREAM_CONTROL = "control"
_STREAM_REQUEST = "request"
_STREAM_DATA = "data"


class MOQTError(Exception):
    """MOQT のプロトコルエラー。"""


class SessionClosedError(MOQTError):
    """セッションが閉じられた。"""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(f"session closed: code={code} reason={reason}")
        self.code = code
        self.reason = reason


@dataclass(slots=True)
class StreamInfo:
    """peer のストリーム 1 本の状態。"""

    kind: str
    """`control` / `request` / `data` のいずれか。"""

    request_id: int | None = None
    """request stream の場合の Request ID。"""

    stream_type: int | None = None
    """data stream の場合の stream type。"""


@dataclass(slots=True)
class TransportOps:
    """トランスポート操作。

    client と server で引数が異なるため、関数として渡す。
    """

    open_uni_stream: Callable[[], Awaitable[int]]
    open_bidi_stream: Callable[[], Awaitable[int]]
    send_stream_data: Callable[[int, bytes, bool], Awaitable[None]]
    reset_stream: Callable[[int, int], Awaitable[None]]
    stop_sending: Callable[[int, int], Awaitable[None]]
    send_datagram: Callable[[bytes], Awaitable[None]]
    close: Callable[[int, str], Awaitable[None]]


@dataclass(slots=True)
class RuntimeEvents:
    """アプリケーションへ通知するイベントの受け口。"""

    on_event: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_established: Callable[[], Awaitable[None]] | None = None
    on_close: Callable[[int, str], Awaitable[None]] | None = None
    on_request: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_request_ok: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_request_error: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_request_terminated: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_request_update: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_publish_done: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_publish_state_notify: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_fill_fetch_stream: Callable[[int], Awaitable[None]] | None = None
    on_goaway: Callable[[NativeEvent], Awaitable[None]] | None = None
    on_object: Callable[[int, NativeEvent, bytes], Awaitable[None]] | None = None
    on_fetch_end: Callable[[str, NativeEvent], Awaitable[None]] | None = None
    on_fetch_closed: Callable[[int], Awaitable[None]] | None = None

    def bind(self, context: object) -> RuntimeEvents:
        """コールバックを接続に紐付けた新しい `RuntimeEvents` を返す。

        server は 1 つのコールバックで複数の接続を扱うため、どの接続で起きた
        イベントかを識別する必要がある。context はコールバックの第 1 引数として
        渡される。
        """

        def wrap(
            callback: Callable[..., Awaitable[None]] | None,
        ) -> Callable[..., Awaitable[None]] | None:
            if callback is None:
                return None

            async def bound(*args: object) -> None:
                await callback(context, *args)

            return bound

        # ここで包んだコールバックは context を第 1 引数に取るため、
        # 呼び出し側の型とは一致しない。呼び出しは文字列で指定した
        # イベント種別に紐付くため、実行時の引数は正しい。

        return RuntimeEvents(
            on_event=wrap(self.on_event),
            on_established=wrap(self.on_established),
            on_close=wrap(self.on_close),
            on_request=wrap(self.on_request),
            on_request_ok=wrap(self.on_request_ok),
            on_request_error=wrap(self.on_request_error),
            on_request_terminated=wrap(self.on_request_terminated),
            on_request_update=wrap(self.on_request_update),
            on_publish_done=wrap(self.on_publish_done),
            on_publish_state_notify=wrap(self.on_publish_state_notify),
            on_fill_fetch_stream=wrap(self.on_fill_fetch_stream),
            on_goaway=wrap(self.on_goaway),
            on_object=wrap(self.on_object),
            on_fetch_end=wrap(self.on_fetch_end),
        )


@dataclass(slots=True)
class SubgroupWriter:
    """送信中の subgroup ストリーム 1 本の状態。

    Object ID は subgroup ストリーム内で差分として表現されるため、
    直前の Object ID を保持する (draft-ietf-moq-transport-23 §11.3.1)。
    """

    stream_id: int
    group_id: int
    subgroup_id_mode: str = SUBGROUP_ID_MODE_ZERO
    """ストリームを開いたときの SUBGROUP_ID_MODE。

    同じ Group のオブジェクトは同じ encoding を続ける
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    last_object_id: int | None = None
    has_properties: bool = False
    """ヘッダが Properties を持つか。

    Properties の有無はヘッダで固定されるため、途中のオブジェクトで変更できない
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """


@dataclass(slots=True)
class FetchWriter:
    """送信中の fetch ストリーム 1 本の状態。

    fetch ストリームの Group ID と Object ID は直前のオブジェクトを基準に
    差分で表現されるため、直前の値を保持する
    (draft-ietf-moq-transport-23 §11.4.1.1 (Flags))。
    """

    stream_id: int
    request_id: int
    """FETCH_HEADER に載せた Request ID。

    peer が STOP_SENDING を送ってきたときに、状態機械へ fetch の終端として通知するために
    使う (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
    """
    encoder: moqt.FetchEncoder
    """fetch ストリームのエンコーダ (moqt.FetchEncoder)。

    Group ID / Object ID の差分と End of Range の基準は状態を持つため、
    moqt-rs の `FetchStreamEncoder` に任せる
    (draft-ietf-moq-transport-23 §11.4.1.1 (Flags))。
    """
    is_fill_fetch: bool = False
    """fill fetch stream かどうか。

    fill fetch stream への STOP_SENDING は subscription に影響しない独立 cancel として
    状態機械が吸収するため、fetch の終端として通知してはならない
    (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。
    """
    group_order: int = GROUP_ORDER_ASCENDING
    """要求された GROUP_ORDER。

    Group ID の差分の解決方向を決める。ストリームごとに解決した値を保持し、
    同じ fetch stream 内では変えない
    (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter))。
    """


@dataclass(slots=True)
class _PendingRequest:
    """自側が開始した request の待ち合わせ状態。"""

    future: asyncio.Future[NativeEvent] = field(default_factory=asyncio.Future)


class Runtime:
    """1 本の MOQT transport session 上で MOQT セッションを駆動する。"""

    def __init__(
        self,
        *,
        client: bool,
        implementation: str,
        ops: TransportOps,
        events: RuntimeEvents,
        transport: str = Transport.WebTransportOverHTTP3,
        on_task_error: Callable[[BaseException], Awaitable[None]] | None = None,
        control_message_timeout: float | None = None,
        data_stream_timeout: float | None = None,
        setup_options: dict[int, object] | None = None,
    ) -> None:
        # Setup Option は SETUP の交換でだけ使う。MOQT_IMPLEMENTATION は
        # implementation 引数が担うため setup_options には含めない
        # (draft-ietf-moq-transport-23 §16.4 (Setup Options))。
        #
        # `transport` は `moqt.moq.Transport` の値である。状態機械は SETUP に載せられる
        # Setup Option を接続方式ごとに検証するため、I/O 層が選んだ方式をそのまま渡す
        # (§9.1.1 (AUTHORITY) / §9.1.2 (PATH))。
        options = dict(setup_options) if setup_options is not None else None
        self._core = (
            _native.Session.client(implementation, options, str(transport))
            if client
            else _native.Session.server(implementation, options, str(transport))
        )
        # タイムアウトは既定で無効である。設定すると tick が期限を判定し、期限切れの
        # セッションを SESSION_CONTROL_MESSAGE_TIMEOUT / SESSION_DATA_STREAM_TIMEOUT で
        # 終了する (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
        if control_message_timeout is not None:
            self._core.set_control_message_timeout_ms(_to_milliseconds(control_message_timeout))
        if data_stream_timeout is not None:
            self._core.set_data_stream_timeout_ms(_to_milliseconds(data_stream_timeout))
        self._ops = ops
        self._events = events
        self._on_task_error = on_task_error

        # stream_id ごとの状態
        self._streams: dict[int, StreamInfo] = {}
        # 自側制御ストリームの ID
        self._local_control_stream_id: int | None = None
        # 自側が開始した request の待ち合わせ (Request ID 索引)
        self._pending_requests: dict[int, _PendingRequest] = {}
        # 自側が開始した request の request stream ID (Request ID 索引)
        self._request_streams: dict[int, int] = {}
        # peer から届いた request の request stream ID (Request ID 索引)
        #
        # `_streams` はストリームの終端通知で消えるが、peer の FIN は方向ごとの終端で
        # あって cancel ではないため、自側はまだ応答を送れる。終端後も送信先を引ける
        # ように別に保持する (draft-ietf-moq-transport-23 §6.4.2.2
        # (Graceful Request Stream Closure))。
        self._incoming_request_streams: dict[int, int] = {}
        # peer から届いた namespace の発見・告知 request のうち、状態機械が自動拒否
        # しなかったもの (Request ID 索引)
        #
        # 状態機械は予約 namespace や GOAWAY 後の request を同じ受信呼び出しの中で
        # REQUEST_ERROR として拒否する。拒否済みの request へ重ねて応答しないよう、
        # イベントのバッチを処理し終えてから残った request だけを拒否する
        # (draft-ietf-moq-transport-23 §9.13 (PUBLISH_NAMESPACE) /
        # §9.14 (SUBSCRIBE_NAMESPACE) / §9.17 (SUBSCRIBE_TRACKS))。
        self._pending_namespace_requests: dict[int, NativeEvent] = {}
        # 自側が開始したストリーム ID
        self._local_streams: set[int] = set()
        # stream type を通知済みのデータストリーム
        self._data_stream_types: dict[int, int] = {}
        # 自側が開始した subgroup ストリームの送信状態 (Request ID 索引)
        self._subgroups: dict[int, SubgroupWriter] = {}
        # 自側が開いた fetch stream の送信状態 (stream ID 索引)
        self._fetch_streams: dict[int, FetchWriter] = {}
        # fill fetch stream を開くときに使う実効 GROUP_ORDER (Request ID 索引)
        #
        # 状態機械は open_fill_fetch_stream イベントに、FILL_PARAMETERS の内側・購読・
        # Track Properties・既定値をこの順で解決した GROUP_ORDER を載せる。開くストリームの
        # エンコーダへその値を渡すため、イベント処理から開設処理まで一時的に保持する
        # (draft-ietf-moq-transport-23 §3.4 (Fill Semantics) /
        # §9.19.8 (GROUP ORDER Parameter))。
        self._fill_fetch_group_orders: dict[int, int] = {}
        # 購読が確定していない Track Alias 宛てのデータグラムと、その再試行回数
        self._pending_datagrams: deque[tuple[bytes, int]] = deque()
        self._closed = False

    # ─── 状態 ───────────────────────────────────────────────

    @property
    def session(self) -> _native.Session:
        """この接続が駆動している native の状態機械 (moqt-rs の `Session`) を返す。

        テストから実装の細部を直接操作・観測するための低レベル API である。
        `Runtime` を経由せず状態機械を進めると、`Runtime` が保持するストリームや
        request の簿記と食い違い、以降のイベント処理が壊れうる。
        """
        return self._core

    def subscription_track_alias(self, request_id: int) -> int:
        """subscription の Track Alias を返す。未確定の場合は 0 を返す。"""
        return self._core.subscription_track_alias(request_id) or 0

    @property
    def established(self) -> bool:
        """SETUP 交換が完了し、セッションが閉じられていないかを返す。"""
        return self._core.established and not self._closed

    @property
    def peer_setup_options(self) -> dict[int, object]:
        """peer が SETUP で宣言した Setup Option を返す。

        キーは Setup Option Type、値は偶数型なら `int`、奇数型なら `bytes` である。
        AUTHORIZATION_TOKEN は Token の辞書のリストになる。SETUP を受信して
        いない場合は空の辞書を返す
        (draft-ietf-moq-transport-23 §9.1 (SETUP) / §16.4 (Setup Options))。
        """
        return dict(self._core.peer_setup_options())

    @property
    def closed(self) -> bool:
        """セッションが閉じられたかを返す。"""
        return self._closed

    @property
    def peer_max_auth_token_cache_size(self) -> int:
        """peer が SETUP で宣言した MAX_AUTH_TOKEN_CACHE_SIZE を返す。

        宣言が無い場合は 0 である。AUTHORIZATION_TOKEN の Token Alias を登録する
        アプリは、この値と登録量を突き合わせて peer の上限に収まるか判断する
        (draft-ietf-moq-transport-23 §9.1.3 (MAX_AUTH_TOKEN_CACHE_SIZE))。
        """
        return self._core.peer_max_auth_token_cache_size

    @property
    def peer_alias_retention_ms(self) -> int:
        """キャンセル済み peer publisher alias の保持期間 (ms) を返す。

        draft-ietf-moq-transport-23 §3.1.3 (Track Alias) の SHOULD に対応する
        保持期間である。
        """
        return self._core.peer_alias_retention_ms

    def set_peer_alias_retention_ms(self, retention_ms: int) -> None:
        """キャンセル済み peer publisher alias の保持期間 (ms) を設定する。

        0 を設定すると保持は実質無効になる。既に登録済みの保持期限は変わらない。
        """
        self._core.set_peer_alias_retention_ms(retention_ms)

    @property
    def control_message_timeout_ms(self) -> int | None:
        """制御メッセージの応答待ちタイムアウト (ms) を返す。

        無効の場合は `None` である
        (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
        """
        return self._core.control_message_timeout_ms

    @property
    def data_stream_timeout_ms(self) -> int | None:
        """データストリームの停止を検出するタイムアウト (ms) を返す。

        無効の場合は `None` である
        (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
        """
        return self._core.data_stream_timeout_ms

    def goaway_drain_snapshot(self) -> dict[str, list[int]]:
        """GOAWAY の drain を妨げている Request ID を返す。

        キーは `blocking_subscription_request_ids` / `blocking_fetch_request_ids` /
        `blocking_track_status_request_ids` である。GOAWAY を送った後にこれらが
        空になった時点で、drain が完了したと判断できる
        (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration) /
        §9.2 (GOAWAY))。
        """
        return {key: list(value) for key, value in self._core.goaway_drain_snapshot().items()}

    @property
    def goaway_drain_ready(self) -> bool:
        """GOAWAY の drain が完了しているかを返す。

        drain を妨げる request が 1 件も無ければ `True` である
        (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration))。
        """
        return self._core.goaway_drain_ready()

    def open_outgoing_fill_stream_count(self, request_id: int) -> int:
        """指定 subscription で open 中の送信 fill fetch stream 数を返す。

        1 つの subscription に複数本の fill fetch stream が同時に開くことがある
        (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。
        """
        return self._core.open_outgoing_fill_stream_count(request_id)

    def stopped_outgoing_subgroup_error_code(
        self,
        request_id: int,
        track_alias: int,
        group_id: int,
        subgroup_id: int | None = None,
    ) -> tuple[bool, int | None]:
        """STOP_SENDING を受けて再オープン禁止になった Subgroup を照会する。

        戻り値は `(再オープン禁止かどうか, peer が載せたアプリケーションエラーコード)` の
        組である。エラーコードが `None` の場合はコードを解釈できなかったことを表す
        (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams) /
        §12.5 (Stream Reset Error Codes))。`subgroup_id` を省略した場合は FirstObjectId
        モードの未解決 subgroup を表す。

        記録時のキーと完全一致するエントリだけを返す。再オープン禁止の判定は alias を
        共有する別 request のエントリも照合するため、`False` でも再オープンが禁止されて
        いる場合がある。
        """
        return self._core.stopped_outgoing_subgroup_error_code(
            request_id, track_alias, group_id, subgroup_id
        )

    def subscription_state(self, request_id: int) -> dict[str, object] | None:
        """指定 Request ID の subscription の状態を返す。

        保持していない Request ID の場合は `None` である。全件は
        `subscriptions()` で取得する。値は状態機械のスナップショットであり、
        参照しても状態は変化しない。
        """
        return self._core.subscription(request_id)

    def subscriptions(self) -> dict[int, dict[str, object]]:
        """自側が保持する全 subscription の状態を Request ID をキーにして返す。

        値は状態機械のスナップショットであり、参照しても状態は変化しない。
        """
        return dict(self._core.subscriptions())

    def fetch_state(self, request_id: int) -> dict[str, object] | None:
        """指定 Request ID の fetch の状態を返す。

        保持していない Request ID の場合は `None` である。`fetch` は FETCH を
        開始する API であるため、状態の照会はこの名前で行う。全件は
        `fetches()` で取得する。値は状態機械のスナップショットであり、
        参照しても状態は変化しない。
        """
        return self._core.fetch(request_id)

    def fetches(self) -> dict[int, dict[str, object]]:
        """自側が保持する全 fetch の状態を Request ID をキーにして返す。

        値は状態機械のスナップショットであり、参照しても状態は変化しない。
        """
        return dict(self._core.fetches())

    def track_status_state(self, request_id: int) -> dict[str, object] | None:
        """指定 Request ID の TRACK_STATUS の状態を返す。

        保持していない Request ID の場合は `None` である。`track_status` は
        TRACK_STATUS を送る API であるため、状態の照会はこの名前で行う。全件は
        `track_status_requests()` で取得する。値は状態機械のスナップショットであり、
        参照しても状態は変化しない。
        """
        return self._core.track_status_request(request_id)

    def track_status_requests(self) -> dict[int, dict[str, object]]:
        """自側が保持する全 TRACK_STATUS の状態を Request ID をキーにして返す。

        値は状態機械のスナップショットであり、参照しても状態は変化しない。
        """
        return dict(self._core.track_status_requests())

    def forget_track_status(self, request_id: int) -> bool:
        """応答済みの TRACK_STATUS を状態機械から破棄する。

        破棄できた場合は `True` を返す。応答を受信していない TRACK_STATUS と、
        保持していない Request ID では `False` を返す。応答前に request stream が
        終端した場合はエラー応答として記録されるため破棄できる
        (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。
        """
        return bool(self._core.forget_track_status(request_id))

    def cleanup_terminated_requests(self) -> None:
        """終了した request を状態機械から回収する。

        状態機械は request ごとに購読状態と送受信ストリームの簿記を保持するため、
        終了した request を回収しないと長時間動くセッションでメモリ使用量が増え続ける。
        購読が終了しても同じ Request ID への参照が残っている可能性があるため、
        回収は `*_cleanup_ready` が真を返したときだけ行う。

        TRACK_STATUS には `*_cleanup_ready` が無いため、応答の有無と終端の有無で判断する
        (draft-ietf-moq-transport-23 §9.12 (TRACK_STATUS))。

        自側が publisher (responder) の TRACK_STATUS は、応答を送る前に peer が cancel
        すると response を持たないまま終端する。終端した entry は応答を送れないため
        回収できる (§6.4.2.3 (Request Cancellation and Rejection))。
        """
        for request_id in list(self._core.subscriptions()):
            if self._core.subscription_cleanup_ready(request_id) is True:
                self._core.forget_subscription(request_id)
        for request_id in list(self._core.fetches()):
            if self._core.fetch_cleanup_ready(request_id) is not True:
                continue
            entry = self._core.fetch(request_id)
            if entry is None:
                continue
            # publisher 側でデータストリームを終端済みの fetch は、bidi request stream
            # が開いていても破棄できる。破棄後に届く bidi request stream の終端は
            # 状態機械が `rejected_request_ids` で no-op として吸収する。それ以外の
            # fetch を bidi request stream の終端前に破棄すると、後から届く
            # request stream の終端が unknown request id のプロトコル違反になる
            # (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
            # publisher 側 fetch の `Established` はデータストリーム終端済みの状態で
            # あり、`fetch_cleanup_ready` が真になるのはその場合だけである。
            publisher_finished = (
                entry.get("my_role") == "publisher" and entry.get("state") == "established"
            )
            if not publisher_finished and self._request_stream_is_open(request_id):
                continue
            self._core.forget_fetch(request_id)
        for request_id in list(self._core.track_status_requests()):
            entry = self._core.track_status_request(request_id)
            if entry is not None and (entry["response"] != "pending" or entry["terminated"]):
                self._core.forget_track_status(request_id)

    def _request_stream_is_open(self, request_id: int) -> bool:
        """指定 Request ID の bidi request stream がまだ開いているかを返す。

        状態機械は request stream の終端通知を受けるまで request を保持する。
        `_streams` はストリームの終端通知の先頭で除去してから状態機械へ通知する
        ため、`_streams` に request の項目が残っているかで開いているかを判定する。
        自側が開始した request は `_request_streams`、peer から届いた request は
        `_incoming_request_streams` に対応があるが、peer の FIN 後も応答を送れるよう
        `_incoming_request_streams` は残るため、対応する stream が `_streams` に
        残っているかを併せて確認する。
        """
        for stream_id in (
            self._request_streams.get(request_id),
            self._incoming_request_streams.get(request_id),
        ):
            if stream_id is None:
                continue
            info = self._streams.get(stream_id)
            if info is not None and info.kind == _STREAM_REQUEST:
                return True
        return any(
            info.kind == _STREAM_REQUEST and info.request_id == request_id
            for info in self._streams.values()
        )

    # ─── 開始と終了 ─────────────────────────────────────────

    async def start(self) -> None:
        """制御ストリームを開いて SETUP を送信する。"""
        # 状態機械を先に開始する。ストリームの開設待ちの間に定期処理や受信が
        # 走っても、初期イベントが失われないようにするためである
        setup = self._core.start()
        stream_id = await self._ops.open_uni_stream()
        if stream_id < 0:
            raise ConnectionError("failed to open the local MOQT control stream")
        self._local_control_stream_id = stream_id
        self._local_streams.add(stream_id)
        self._streams[stream_id] = StreamInfo(kind=_STREAM_CONTROL)
        await self._ops.send_stream_data(stream_id, setup, False)
        # 状態機械は最初の tick で時計を記録し、それより前に登録されたデータストリームを
        # DATA_STREAM_TIMEOUT の監視対象にしない。SETUP の直後に届くストリームも監視できる
        # よう、定期処理を待たずに時計を 1 度進める
        await self._apply_events(self._core.tick(_now_milliseconds()))

    async def close(self, code: int = 0, reason: str = "") -> None:
        """MOQT セッションを閉じる。"""
        if self._closed:
            return
        self._closed = True
        # セッションが終了すると購読が確定することはないため、保持を捨てる
        self._pending_datagrams.clear()
        with contextlib.suppress(Exception):
            await self._apply_events(self._core.close(code, reason))
        await self._ops.close(code, reason)

    async def receive_session_closed(self, code: int = 0, reason: str = "") -> None:
        """peer が transport 層でセッションを終了したことを反映する。

        transport が観測した終了コードと理由を状態機械へ渡し、`peer_closed` イベントとして
        処理する。transport は既に閉じているため、ここから close は送らない。
        状態機械が既に終了している場合はイベントが発行されないため、その場合は
        このコードと理由でセッションを終了状態にする
        (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
        """
        if self._closed:
            return
        await self._apply_events(self._core.recv_session_closed(code, reason))
        if not self._closed:
            await self._finish_session(code, reason)

    # ─── 低レベル操作 ───────────────────────────────────────

    async def open_stream(self, *, bidirectional: bool = False) -> int:
        """ストリームを開設し、その stream ID を返す。

        自側が開いたストリームとして記録するだけで、用途 (制御 / request / data) の
        登録は行わない。送るバイト列をテストから組み立てるための低レベル API である。
        用途を登録しないまま request stream として使うと、`Runtime` が
        `register_local_request_stream` で持つ対応と食い違うため注意すること。

        Returns:
            ストリーム ID
        """
        open_stream = self._ops.open_bidi_stream if bidirectional else self._ops.open_uni_stream
        stream_id = await open_stream()
        if stream_id < 0:
            raise ConnectionError("failed to open a stream")
        self._local_streams.add(stream_id)
        return stream_id

    async def send_stream_data(self, stream_id: int, data: bytes, fin: bool = False) -> None:
        """ストリームへバイト列をそのまま書き込む。

        状態機械を介さないため、フレーミングの検証は行われない。
        """
        await self._ops.send_stream_data(stream_id, data, fin)

    async def reset_stream(self, stream_id: int, error_code: int = 0) -> None:
        """ストリームを reset する。"""
        await self._ops.reset_stream(stream_id, error_code)

    async def stop_sending_stream(self, stream_id: int, error_code: int = 0) -> None:
        """ストリームへ STOP_SENDING を送る。

        request の終端として STOP_SENDING を送る場合は `stop_sending` を使うこと。
        """
        await self._ops.stop_sending(stream_id, error_code)

    async def send_datagram(self, data: bytes) -> None:
        """データグラムをそのまま送る。

        状態機械を介さないため、フィルタ評価とオブジェクト構造の検証は行われない。
        """
        await self._ops.send_datagram(data)

    # ─── 受信 ───────────────────────────────────────────────

    async def receive_stream(self, stream_id: int, data: bytes) -> None:
        """WebTransport の受信データをストリーム種別に振り分ける。"""
        info = self._streams.get(stream_id)
        if info is None:
            info = self._classify_stream(stream_id, data)
            if info is None:
                # stream type の varint が途中の場合は次の断片で判定する
                return

        if info.kind == _STREAM_CONTROL:
            await self._apply_events(self._core.receive_control(data))
        elif info.kind == _STREAM_REQUEST:
            role = "local" if stream_id in self._local_streams else "peer"
            await self._apply_events(self._core.receive_request_stream(stream_id, data, role))
        else:
            # 単方向ストリームは先頭に stream type の varint を持つ。生バイト列は
            # そのままネイティブ実装へ渡し、種別だけを最初の断片で通知する
            stream_type = self._data_stream_types.get(stream_id)
            if stream_type is None:
                stream_type = _decode_first_varint(data)
                if stream_type is None:
                    # varint が途中の場合は次の断片で判定する
                    return
                self._data_stream_types[stream_id] = stream_type
            try:
                _objects, events = self._core.receive_data_stream(stream_id, data, stream_type)
            except Exception as error:
                # Malformed Track の検出は購読単位の cancel であり、セッションは閉じない。
                # cancel のイベントを取り残さないよう、エラーでも積まれたイベントを処理する
                if not await self._apply_events_or_cancel(error):
                    raise
                return
            await self._apply_events(events)

    async def receive_stream_closed(
        self,
        stream_id: int,
        *,
        reset: bool,
        error_code: int | None = None,
    ) -> None:
        """ストリームの終端を状態機械へ通知する。

        `reset` は終端が RESET_STREAM か FIN かを表す。`error_code` から推測しないのは、
        WebTransport over HTTP/3 が WT_APPLICATION_ERROR の範囲外のコードで
        RESET_STREAM を受信した場合に「アプリケーションエラーコード無しのリセット」
        (`error_code=None`) として通知するためである
        (draft-ietf-webtrans-http3-16 §4.4 (Resetting Data Streams))。QUIC と
        WebTransport over HTTP/2 のリセットは常にコードを持つ。

        トランスポートの終了に伴う終端は、状態機械がプロトコル違反として拒否することが
        ある。例えば制御ストリームは session の生存中に閉じてはならないため
        (draft-ietf-moq-transport-23 §6.4.1 (Unidirectional Streams))、WebTransport session の
        終了と前後して届いた FIN は違反として扱われる。これはアプリケーションが
        対処できる失敗ではないので、例外を送出せずセッションの終了として扱う。
        """
        info = self._streams.pop(stream_id, None)
        self._data_stream_types.pop(stream_id, None)
        if info is None:
            return
        # fetch データストリームの終端で状態機械はイベントを発行しないため、終端前に
        # 対象の fetch の Request ID を控えておき、状態遷移を確認してから通知する
        # (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
        fetch_request_id = self._core.fetch_stream_request_id(stream_id)
        try:
            if info.kind == _STREAM_CONTROL:
                await self._apply_events(
                    self._core.receive_control_stream_closed(reset, error_code)
                )
            elif info.kind == _STREAM_REQUEST:
                await self._apply_events(
                    self._core.receive_request_stream_closed(stream_id, reset, error_code)
                )
            else:
                await self._apply_events(
                    self._core.receive_data_stream_closed(stream_id, reset, error_code)
                )
        except Exception as error:
            # 購読単位の cancel のイベントが積まれている場合があるため、先に処理する
            if await self._apply_events_or_cancel(error):
                return
            logger.debug("MOQT stream close was rejected: stream=%s error=%s", stream_id, error)
            await self._finish_session(0, str(error))
            return
        if fetch_request_id is None:
            return
        entry = self._core.fetch(fetch_request_id)
        if entry is None:
            # fill fetch stream は subscription に紐づくため fetch を持たない
            return
        # 応答 (FETCH_OK) を確認できており、fetch が終端した場合だけ反復を終わらせる。
        # FETCH_OK より先にデータストリームが終端した場合は、FETCH_OK の受信側で終える
        if entry.get("response_received") and entry.get("state") == "terminated":
            await self._notify(self._events.on_fetch_closed, fetch_request_id)

    async def receive_stop_sending(self, stream_id: int, error_code: int | None) -> None:
        """peer が自側の送信ストリームへ STOP_SENDING を送ったことを状態機械へ通知する。

        自側が開いたストリームは fetch stream と subgroup stream / fill fetch stream で
        あり、通知先が異なる。fetch stream への STOP_SENDING は fetch そのものを終端し、
        bidi request stream と uni data stream の reset を指示する
        (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。subgroup stream は
        再オープン禁止として記録される (§11.3.2 (Closing Subgroup Streams))。fill fetch
        stream への STOP_SENDING は subscription に影響しない独立 cancel として状態機械が
        吸収する (§3.4 (Fill Semantics))。

        終端済みのストリームへ遅れて届いた STOP_SENDING は状態機械が拒否する。自側の FIN と
        競合しうるため、例外を送出せずログに記録して継続する
        (I/O 層は STOP_SENDING の受信を終端通知より先に渡す契約である)。
        """
        if self._closed:
            return
        fetch_writer = self._fetch_streams.get(stream_id)
        try:
            if fetch_writer is not None and not fetch_writer.is_fill_fetch:
                events = self._core.fetch_stop_sending_received(fetch_writer.request_id, error_code)
            else:
                events = self._core.recv_data_stream_stop_sending(stream_id, error_code)
        except Exception as error:
            logger.debug("MOQT STOP_SENDING was rejected: stream=%s error=%s", stream_id, error)
            return
        await self._apply_events(events)

    async def retry_pending_data_streams(self) -> None:
        """購読が確定する前に届いたデータストリームを再試行する。

        状態機械が Track Alias を購読へ紐づけられるようになった直後に呼ぶ。
        """
        await self._apply_events(self._core.retry_pending_data_streams())

    async def receive_datagram(self, data: bytes) -> None:
        """WebTransport のデータグラムを状態機械へ渡す。

        購読がまだ確定していない Track Alias 宛てのデータグラムは、状態機械が
        `unknown_track_alias` を返す。この場合は購読が確定したあとに再試行できるよう
        生バイト列を保持する。データグラムには購読の登録に相当する明示的な契機が
        無いため、再試行は定期処理から行う。
        """
        try:
            events = self._core.receive_datagram(data)
        except Exception as error:
            # Malformed Track の検出は購読単位の cancel であり、セッションは閉じない。
            # cancel のイベントを取り残さないよう、エラーでも積まれたイベントを処理する
            if not await self._apply_events_or_cancel(error):
                raise
            return
        if any(event.kind == "unknown_track_alias" for event in events):
            self._hold_datagram(data)
            return
        await self._apply_events(events)

    def _hold_datagram(self, data: bytes) -> None:
        """購読が未確定の Track Alias 宛てのデータグラムを保持する。

        保持する件数には上限を設ける。上限に達するのは、購読が成立しないまま
        データグラムが届き続けている場合だけである。
        """
        if len(self._pending_datagrams) >= MAX_PENDING_DATAGRAMS:
            logger.warning(
                "MOQT dropped a datagram: %d datagrams are already held "
                "and no subscription matches their track alias",
                MAX_PENDING_DATAGRAMS,
            )
            return
        self._pending_datagrams.append((data, 0))

    async def retry_pending_datagrams(self) -> None:
        """保持したデータグラムを購読の確定後に再試行する。

        1 回の呼び出しで保持している各データグラムを 1 回だけ試す。まだ購読が
        確定していないものは到着順を保ったまま保持し直す。
        """
        if self._closed or not self._pending_datagrams:
            return
        # 再試行の対象は呼び出し時点で保持しているものだけにする。失敗したものを
        # 末尾へ戻すため、件数を先に固定する
        for _ in range(len(self._pending_datagrams)):
            data, attempts = self._pending_datagrams.popleft()
            events = self._core.receive_datagram(data)
            if any(event.kind == "unknown_track_alias" for event in events):
                if attempts + 1 >= MAX_DATAGRAM_RETRY_ATTEMPTS:
                    logger.warning(
                        "MOQT dropped a datagram after %d retries: "
                        "no subscription matches its track alias",
                        attempts + 1,
                    )
                    continue
                self._pending_datagrams.append((data, attempts + 1))
                continue
            await self._apply_events(events)

    # ─── 定期処理 ───────────────────────────────────────────

    async def tick(self) -> None:
        """タイムアウトを判定する。

        終了した request の回収もここで行う。購読の drain 満了や data stream の終端は
        イベントを伴わずに後から回収可能になるため、定期処理で観測する。
        """
        if self._closed:
            return
        await self._apply_events(self._core.tick(_now_milliseconds()))
        # 購読が確定する前に届いたデータを再試行する。購読の登録直後の再試行で
        # 拾えなかった分の受け皿であり、データグラムはここでだけ再試行する
        await self._apply_events(self._core.retry_pending_data_streams())
        await self.retry_pending_datagrams()
        self.cleanup_terminated_requests()

    # ─── 要求 ───────────────────────────────────────────────

    async def subscribe(
        self,
        namespace: Sequence[bytes],
        track_name: bytes,
        parameters: dict[int, object] | None = None,
    ) -> tuple[int, NativeEvent]:
        """SUBSCRIBE を送信し、応答を待つ。"""
        merged = dict(parameters or {})
        merged.setdefault(_native.PARAM_SUBSCRIBER_PRIORITY, DEFAULT_SUBSCRIBER_PRIORITY)
        return await self._start_request(
            lambda request_id: self._core.send_subscribe(list(namespace), track_name, merged)
        )

    async def publish(
        self,
        namespace: Sequence[bytes],
        track_name: bytes,
        track_alias: int,
        parameters: dict[int, object] | None = None,
        track_properties: dict[int, object] | None = None,
    ) -> tuple[int, NativeEvent]:
        """PUBLISH を送信し、応答を待つ。"""
        return await self._start_request(
            lambda request_id: self._core.send_publish(
                list(namespace),
                track_name,
                track_alias,
                dict(parameters or {}),
                dict(track_properties or {}),
            )
        )

    async def fetch(
        self,
        namespace: Sequence[bytes],
        track_name: bytes,
        parameters: dict[int, object] | None = None,
        on_request_id: Callable[[int], None] | None = None,
    ) -> tuple[int, NativeEvent]:
        """FETCH を送信し、FETCH_OK を待つ。

        取得範囲は LOCATION_FILTER パラメータで指定する。`on_request_id` は
        Request ID が確定した時点で呼ばれる。FETCH_OK より先に fetch stream の
        オブジェクトが届く場合に備え、応答を待つ前に登録するために使う。
        """
        return await self._start_request(
            lambda request_id: self._core.send_fetch(
                list(namespace), track_name, dict(parameters or {})
            ),
            on_request_id=on_request_id,
        )

    async def send_request_update(
        self,
        request_id: int,
        parameters: dict[int, object] | None = None,
    ) -> None:
        """REQUEST_UPDATE を送信し、REQUEST_OK の受信を待つ。

        応答は同じ request stream で届くため、待ち合わせには `_start_request` を
        使えない (Request ID は状態機械が採番済みである)。
        """
        pending = _PendingRequest()
        self._pending_requests[request_id] = pending
        try:
            await self._apply_events(
                self._core.send_request_update(request_id, dict(parameters or {}))
            )
            await pending.future
        finally:
            self._pending_requests.pop(request_id, None)

    async def send_publish_state_notify(
        self,
        request_id: int,
        parameters: dict[int, object] | None = None,
    ) -> None:
        """PUBLISH_STATE_NOTIFY を送信する。"""
        await self._apply_events(
            self._core.send_publish_state_notify(request_id, dict(parameters or {}))
        )

    async def open_fetch_stream(self, request_id: int) -> int:
        """fetch 応答用の単方向ストリームを開き、状態機械へ登録する。

        Returns:
            ストリーム ID
        """
        stream_id = await self._ops.open_uni_stream()
        if stream_id < 0:
            raise ConnectionError("failed to open a fetch stream")
        await self._apply_events(self._core.send_fetch_header(stream_id, request_id))
        group_order = self._resolve_group_order(request_id)
        encoder = moqt.FetchEncoder(request_id, group_order)
        await self._ops.send_stream_data(stream_id, encoder.header(), False)
        self._local_streams.add(stream_id)
        self._streams[stream_id] = StreamInfo(kind=_STREAM_DATA)
        self._fetch_streams[stream_id] = FetchWriter(
            stream_id=stream_id,
            request_id=request_id,
            group_order=group_order,
            encoder=encoder,
        )
        return stream_id

    async def open_fill_fetch_stream(self, request_id: int) -> int:
        """fill fetch stream を開き、状態機械へ登録する。

        peer から FILL_PARAMETERS 付きの購読要求を受けたときに開く。FETCH_HEADER に
        載せる Request ID は状態機械が通知した値をそのまま使う
        (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。

        Returns:
            ストリーム ID
        """
        stream_id = await self._ops.open_uni_stream()
        if stream_id < 0:
            raise ConnectionError("failed to open a fill fetch stream")
        await self._apply_events(self._core.send_fill_fetch_header(stream_id, request_id))
        # 状態機械が通知した実効 GROUP_ORDER を使う。イベント経由でない呼び出しでは
        # 購読と FETCH の状態から従来どおり解決する
        group_order = self._fill_fetch_group_orders.pop(request_id, None)
        if group_order is None:
            group_order = self._resolve_group_order(request_id)
        encoder = moqt.FetchEncoder(request_id, group_order)
        await self._ops.send_stream_data(stream_id, encoder.header(), False)
        self._local_streams.add(stream_id)
        self._streams[stream_id] = StreamInfo(kind=_STREAM_DATA)
        self._fetch_streams[stream_id] = FetchWriter(
            stream_id=stream_id,
            request_id=request_id,
            is_fill_fetch=True,
            group_order=group_order,
            encoder=encoder,
        )
        return stream_id

    def _resolve_group_order(self, request_id: int) -> int:
        """送信する fetch stream の GROUP_ORDER を状態機械から解決する。

        `GROUP_ORDER` は FETCH と SUBSCRIBE が運ぶ。fill fetch stream は fetch では
        なく subscription に紐づくため、fetch を保持していない場合は subscription の
        値を使う。fill fetch stream では `open_fill_fetch_stream` イベントが運ぶ
        実効 GROUP_ORDER を優先し、この解決はイベント経由でない呼び出しの
        フォールバックとしてだけ使う。どちらも省略していれば既定値の Ascending になる
        (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter) /
        §10.5 (DEFAULT PUBLISHER GROUP ORDER))。
        """
        entry = self._core.fetch(request_id)
        if entry is None:
            entry = self._core.subscription(request_id)
        order = None if entry is None else entry.get("group_order")
        if order == GROUP_ORDER_DESCENDING:
            return GROUP_ORDER_DESCENDING
        return GROUP_ORDER_ASCENDING

    async def send_fetch_stream_object(
        self,
        stream_id: int,
        group_id: int,
        object_id: int,
        payload: bytes,
        *,
        publisher_priority: int = 128,
        subgroup_id: int = 0,
        properties_data: bytes | None = None,
        datagram_origin: bool = False,
    ) -> None:
        """開いた fetch stream へオブジェクトを書き込む。"""
        writer = self._fetch_streams.get(stream_id)
        if writer is None:
            raise MOQTError(f"fetch stream {stream_id} is not open")
        # 宣言長と実データ長が一致しない Properties は状態機械へ通知する前に拒否する
        # (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
        properties_bytes = None if properties_data is None else _properties_blob(properties_data)
        # 状態機械は Range Filter を Subgroup ID / Publisher Priority / Object Properties で
        # 評価する。エンコーダは状態を進めるため、フィルタで破棄するオブジェクトは
        # エンコードせずに送信をやめる
        # (draft-ietf-moq-transport-23 §3.3.3 (Combining Filters))。
        sent, events = self._core.send_fetch_object_with_context(
            stream_id,
            group_id,
            object_id,
            subgroup_id,
            publisher_priority,
            properties_bytes,
        )
        await self._apply_events(events)
        if not sent:
            # ローカルのフィルタで破棄するオブジェクトは送信しない
            return
        try:
            data = writer.encoder.encode_object(
                group_id,
                object_id,
                subgroup_id,
                publisher_priority,
                len(payload),
                properties_data=properties_bytes,
                datagram_origin=datagram_origin,
            )
        except ValueError as error:
            # Group Order と逆方向の Group は差分で表現できない。アプリ向けの
            # エラー種別に変換する
            # (draft-ietf-moq-transport-23 §9.19.8 (GROUP ORDER Parameter))。
            if "group ID delta underflow" in str(error):
                direction = (
                    "descending" if writer.group_order == GROUP_ORDER_DESCENDING else "ascending"
                )
                raise MOQTError(
                    f"fetch stream with a {direction} group order cannot send group {group_id}"
                ) from error
            raise
        await self._ops.send_stream_data(stream_id, data + payload, False)

    async def send_fetch_end_of_range(
        self,
        stream_id: int,
        kind: str,
        group_id: int,
        object_id: int,
    ) -> None:
        """開いた fetch stream へ End of Range を書き込む。

        `kind` は `end_of_non_existent_range` / `end_of_unknown_range` /
        `end_of_timed_out_range` のいずれかである
        (draft-ietf-moq-transport-23 §11.4.1 (Fetch Header) Table 8)。
        """
        writer = self._fetch_streams.get(stream_id)
        if writer is None:
            raise MOQTError(f"fetch stream {stream_id} is not open")
        method = getattr(writer.encoder, f"encode_{kind}", None)
        if method is None:
            raise MOQTError(f"unknown end of range kind: {kind}")
        data = method(group_id, object_id)
        # End of Range は Object ではないため Location の検証もフィルタ評価も受けない
        # (draft-ietf-moq-transport-23 §11.4.2 (End of Range))。
        await self._apply_events(self._core.send_fetch_end_of_range(stream_id))
        await self._ops.send_stream_data(stream_id, data, False)

    async def send_fetch_end_marker(self, stream_id: int, kind: str) -> None:
        """fetch stream へ End of Group / End of Track を書き込む。

        marker は直前の Object を基準にするため、エンコーダが状態を保持している
        (draft-ietf-moq-transport-23 §11.4.2.2 (Prior Object Fields))。
        """
        writer = self._fetch_streams.get(stream_id)
        if writer is None:
            raise MOQTError(f"fetch stream {stream_id} is not open")
        method = getattr(writer.encoder, f"encode_{kind}", None)
        if method is None:
            raise MOQTError(f"unknown end marker: {kind}")
        await self._ops.send_stream_data(stream_id, method(), False)

    async def close_fetch_stream(self, stream_id: int) -> None:
        """fetch stream を終了する。"""
        self._fetch_streams.pop(stream_id, None)
        await self._ops.send_stream_data(stream_id, b"", True)
        await self._apply_events(self._core.send_fetch_data_stream_closed(stream_id))

    async def send_fetch_ok(
        self,
        request_id: int,
        *,
        parameters: dict[int, object] | None = None,
        track_properties: dict[int, object] | None = None,
    ) -> None:
        """FETCH_OK を送信する。

        draft-23 では FETCH_OK は REQUEST_OK に統合され、応答範囲の終端は状態機械が
        要求と LARGEST_OBJECT から確定する。アプリは EXPIRES / LARGEST_OBJECT などの
        パラメータだけを指定する
        (draft-ietf-moq-transport-23 §9.3 (REQUEST_OK) / §3.2 (Fetch))。
        """
        await self._apply_events(
            self._core.send_fetch_ok(
                request_id,
                dict(parameters or {}),
                dict(track_properties or {}),
            )
        )

    async def _start_request(
        self,
        send: Callable[[int], Iterable[NativeEvent]],
        on_request_id: Callable[[int], None] | None = None,
    ) -> tuple[int, NativeEvent]:
        """自側が開始する request を送信し、応答を待つ。

        Request ID はプロトコル状態機械が採番する。I/O 層は `send_request`
        イベントで通知される ID をストリームへ対応付ける。
        """
        pending = _PendingRequest()
        request_id: int | None = None
        events = send(0)
        for event in events:
            if event.kind == "send_request" and event.request_id is not None:
                request_id = event.request_id
                self._pending_requests[request_id] = pending
                if on_request_id is not None:
                    on_request_id(request_id)
            await self._apply_events([event])
        if request_id is None:
            raise MOQTError("request message did not produce a send_request event")
        try:
            return request_id, await pending.future
        except SessionClosedError:
            self._pending_requests.pop(request_id, None)
            raise
        except BaseException:
            self._pending_requests.pop(request_id, None)
            raise

    async def send_request_ok(
        self,
        request_id: int,
        parameters: dict[int, object] | None = None,
        track_properties: dict[int, object] | None = None,
    ) -> None:
        """REQUEST_OK を送信する。"""
        await self._apply_events(
            self._core.send_request_ok(
                request_id, dict(parameters or {}), dict(track_properties or {})
            )
        )

    async def send_subscribe_ok(
        self,
        request_id: int,
        track_alias: int,
        parameters: dict[int, object] | None = None,
        track_properties: dict[int, object] | None = None,
    ) -> None:
        """SUBSCRIBE_OK を送信する。"""
        await self._apply_events(
            self._core.send_subscribe_ok(
                request_id,
                track_alias,
                dict(parameters or {}),
                dict(track_properties or {}),
            )
        )

    async def send_request_error(
        self,
        request_id: int,
        error_code: int,
        reason: str,
        retry_interval: int = 0,
    ) -> None:
        """REQUEST_ERROR を送信する。"""
        await self._apply_events(
            self._core.send_request_error(request_id, error_code, retry_interval, reason)
        )

    async def send_publish_done(
        self,
        request_id: int,
        status_code: int,
        reason: str = "",
    ) -> None:
        """PUBLISH_DONE を送信する。"""
        await self._apply_events(
            self._core.send_publish_done_for_subscription(request_id, status_code, reason)
        )

    async def send_goaway(self, timeout: int = 0, new_session_uri: bytes = b"") -> None:
        """GOAWAY を送信する。

        `new_session_uri` は移行先のセッション URI である。Server はこれで移行先を
        通知でき、Client は空の URI しか送れない。`MAX_NEW_SESSION_URI_LENGTH` を
        超える値は送信せずに `MOQTError` にする
        (draft-ietf-moq-transport-23 §9.2 (GOAWAY))。
        """
        if len(new_session_uri) > moqt.MAX_NEW_SESSION_URI_LENGTH:
            raise MOQTError(
                f"new_session_uri must be at most {moqt.MAX_NEW_SESSION_URI_LENGTH} bytes: "
                f"got {len(new_session_uri)} bytes"
            )
        await self._apply_events(self._core.send_goaway(new_session_uri, timeout))

    async def stop_sending(self, request_id: int) -> None:
        """subscription を終了する (subscriber 側の STOP_SENDING)。"""
        await self._apply_events(self._core.stop_sending(request_id))

    async def send_fetch_stop_sending(self, request_id: int) -> None:
        """fetch を取り消す (subscriber 側の STOP_SENDING)。

        状態機械は bidi request stream と fetch stream の終端を確認したうえで
        fetch を回収する (draft-ietf-moq-transport-23 §3.2.4 (Fetch State Management))。
        """
        await self._apply_events(self._core.send_fetch_stop_sending(request_id))

    async def reset_subgroup(self, request_id: int, error_code: int) -> None:
        """送信中の subgroup ストリームを reset する。

        送信済みのオブジェクトは破棄される
        (draft-ietf-moq-transport-23 §12.5 (Stream Reset Error Codes))。
        """
        writer = self._subgroups.pop(request_id, None)
        if writer is None:
            raise MOQTError(f"subscription {request_id} has no subgroup stream")
        self._local_streams.discard(writer.stream_id)
        self._streams.pop(writer.stream_id, None)
        await self._apply_events(
            self._core.reset_outgoing_data_stream(writer.stream_id, error_code)
        )

    async def reset_subgroup_at(self, request_id: int, reliable_size: int, error_code: int) -> None:
        """送信中の subgroup ストリームを RESET_STREAM_AT で reset する。

        先頭 `reliable_size` バイトは peer へ確実に届き、残りは破棄される
        (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams))。
        `reliable_size` は stream type と subgroup ヘッダを含む送信済みバイト数である。
        """
        writer = self._subgroups.pop(request_id, None)
        if writer is None:
            raise MOQTError(f"subscription {request_id} has no subgroup stream")
        self._local_streams.discard(writer.stream_id)
        self._streams.pop(writer.stream_id, None)
        await self._apply_events(
            self._core.reset_outgoing_data_stream(writer.stream_id, error_code, reliable_size)
        )

    # ─── オブジェクト送信 ───────────────────────────────────

    async def send_subgroup_object(
        self,
        request_id: int,
        track_alias: int,
        group_id: int,
        object_id: int,
        payload: bytes,
        *,
        subgroup_id: int | None = None,
        subgroup_id_mode: str | None = None,
        publisher_priority: int | None = None,
        end_of_group: bool = False,
        status: int | None = None,
        properties_data: bytes | None = None,
    ) -> None:
        """subgroup ストリームでオブジェクトを送信する。

        同じ Request ID と Group ID のストリームが既にあれば再利用する。
        Object ID はストリーム内で差分として表現されるため、直前の値との差を書く。

        `subgroup_id_mode` は Subgroup ID のエンコードモードである。省略した場合は
        `subgroup_id` を渡せば `explicit`、渡さなければ `zero` になる。
        `first_object_id` を選ぶと Subgroup ID フィールドを送らず、このストリームの
        最初の Object ID が Subgroup ID になる。モードは Group ごとに固定され、
        同じ Group の途中で違うモードを指定すると `MOQTError` になる
        (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。

        `properties_data` の有無は、そのストリームの最初のオブジェクトでヘッダの
        PROPERTIES bit に固定される
        (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。以降のオブジェクトの
        Properties の有無がヘッダと食い違うと `MOQTError` になる。
        """
        mode = _resolve_subgroup_id_mode(subgroup_id, subgroup_id_mode)
        # 状態を進める前にバイト列を組み立て、不正な組み合わせでは送信も状態更新もしない
        writer = self._subgroups.get(request_id)
        opens_stream = writer is None or writer.group_id != group_id
        # ヘッダの PROPERTIES bit は subgroup 内の全オブジェクトで一貫していなければ
        # ならない。食い違うオブジェクトを書くとヘッダと矛盾した wire になる
        if not opens_stream and writer.has_properties != (properties_data is not None):
            expected = "with" if writer.has_properties else "without"
            raise MOQTError(
                f"stream for request {request_id} carries objects {expected} properties; "
                "properties must be consistent within a subgroup"
            )
        # SUBGROUP_ID_MODE も subgroup 内で一貫していなければならない。ヘッダと
        # 食い違うモードで書くと受信側が Subgroup ID を解決できなくなる
        if not opens_stream and writer.subgroup_id_mode != mode:
            raise MOQTError(
                f"stream for request {request_id} uses subgroup id mode "
                f"{writer.subgroup_id_mode}; a subgroup cannot change its subgroup id mode"
            )
        # Object ID は subgroup ストリーム内の差分として表現する。新しいストリームを
        # 開く場合は絶対値で書くため、直前の Group の Object ID を基準にしない
        # (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))
        delta = (
            object_id
            if opens_stream or writer is None or writer.last_object_id is None
            else object_id - writer.last_object_id - 1
        )
        # 状態機械が OBJECT_PROPERTY_FILTER を評価するバイト列と、wire へ書く
        # バイト列を同一にする。moqt-rs の `Session::send_subgroup_object` は
        # `Properties Length | Key-Value-Pairs` の生バイト列を受け取る
        # (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
        properties_bytes = None if properties_data is None else _properties_blob(properties_data)
        data = _encode_subgroup_object(delta, payload, status, properties_bytes)

        if opens_stream:
            if writer is not None:
                await self._finish_subgroup_writer(request_id, writer)
            writer = await self._open_subgroup(
                request_id,
                track_alias,
                group_id,
                subgroup_id,
                mode,
                publisher_priority,
                end_of_group,
                has_properties=properties_data is not None,
            )
            self._subgroups[request_id] = writer

        allowed, events = self._core.send_subgroup_object(
            writer.stream_id, object_id, properties_bytes
        )
        await self._apply_events(events)
        if not allowed:
            # ローカルのフィルタで破棄するオブジェクトは送信しない
            return

        writer.last_object_id = object_id
        await self._ops.send_stream_data(writer.stream_id, data, False)

    async def _open_subgroup(
        self,
        request_id: int,
        track_alias: int,
        group_id: int,
        subgroup_id: int | None,
        subgroup_id_mode: str,
        publisher_priority: int | None,
        end_of_group: bool,
        *,
        has_properties: bool = False,
    ) -> SubgroupWriter:
        """新しい subgroup ストリームを開いてヘッダを書き込む。"""
        stream_id = await self._ops.open_uni_stream()
        if stream_id < 0:
            raise ConnectionError("failed to open a subgroup stream")
        # Subgroup ID フィールドを書くのは explicit モードだけである
        header_subgroup_id = subgroup_id if subgroup_id_mode == SUBGROUP_ID_MODE_EXPLICIT else None
        await self._apply_events(
            self._core.send_subgroup_header(
                stream_id,
                request_id,
                track_alias,
                group_id,
                header_subgroup_id,
                subgroup_id_mode,
                publisher_priority,
                has_properties,
                end_of_group,
                False,
            )
        )
        header = _encode_subgroup_header(
            track_alias,
            group_id,
            header_subgroup_id,
            publisher_priority,
            subgroup_id_mode=subgroup_id_mode,
            has_properties=has_properties,
            end_of_group=end_of_group,
        )
        await self._ops.send_stream_data(stream_id, header, False)
        self._local_streams.add(stream_id)
        self._streams[stream_id] = StreamInfo(kind=_STREAM_DATA)
        return SubgroupWriter(
            stream_id=stream_id,
            group_id=group_id,
            subgroup_id_mode=subgroup_id_mode,
            has_properties=has_properties,
        )

    async def _finish_subgroup_writer(self, request_id: int, writer: SubgroupWriter) -> None:
        """subgroup ストリームを FIN で終了する。"""
        self._subgroups.pop(request_id, None)
        await self._ops.send_stream_data(writer.stream_id, b"", True)
        await self._apply_events(self._core.send_data_stream_closed(writer.stream_id, False, None))

    async def finish_subgroup(self, request_id: int) -> None:
        """送信中の subgroup ストリームを終了する。"""
        writer = self._subgroups.get(request_id)
        if writer is not None:
            await self._finish_subgroup_writer(request_id, writer)

    async def send_object_datagram(
        self,
        request_id: int,
        group_id: int,
        object_id: int,
        payload: bytes,
        publisher_priority: int | None = None,
        properties_data: bytes | None = None,
        status: int | None = None,
        end_of_group: bool = False,
    ) -> None:
        """オブジェクトデータグラムを送信する。

        `end_of_group` を真にすると END_OF_GROUP bit を立て、同じ Group ID で
        `object_id` より大きい Object ID の Object が存在しないことを宣言する
        (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。STATUS との同時指定は
        無効な Type 値であり、状態機械がプロトコル違反として拒否する。
        """
        track_alias = self._core.subscription_track_alias(request_id)
        if track_alias is None:
            raise MOQTError(f"subscription {request_id} has no track alias")
        # 状態機械がフィルタ評価に使うバイト列と wire へ書くバイト列を同一にする。
        # 宣言長と実データ長が一致しない Properties はここで拒否する
        # (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
        properties_bytes = None if properties_data is None else _properties_blob(properties_data)
        # 状態機械へ通知する前にバイト列を組み立て、不正な組み合わせでは送信しない
        datagram = _encode_object_datagram(
            track_alias,
            group_id,
            object_id,
            payload,
            publisher_priority,
            properties_bytes=properties_bytes,
            end_of_group=end_of_group,
            status=status,
        )
        if len(datagram) > moqt.MAX_DATAGRAM_SIZE:
            # 上限を超えたデータグラムは経路によっては通知なく破棄され、送信側から
            # 検知できない (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
            # 原因が分からないまま受信待ちで止まらないよう、送信前に警告する
            logger.warning(
                "MOQT datagram size %d exceeds the portable limit %d; "
                "it may be dropped by the path without notification. "
                "Use a subgroup stream for larger objects.",
                len(datagram),
                moqt.MAX_DATAGRAM_SIZE,
            )
        allowed, events = self._core.send_object_datagram(
            request_id, group_id, object_id, properties_bytes, status, end_of_group
        )
        await self._apply_events(events)
        if not allowed:
            # ローカルのフィルタで破棄するオブジェクトは送信しない
            return
        await self._ops.send_datagram(datagram)

    # ─── ストリーム種別の判定 ───────────────────────────────

    def _classify_stream(self, stream_id: int, data: bytes) -> StreamInfo | None:
        """未登録ストリームの種別を判定する。

        MOQT の双方向ストリームは request stream、単方向ストリームは制御ストリーム
        または data stream である。QUIC のストリーム ID は下位 2 ビットで向きを
        表すため (RFC 9000 §2.1)、データ本体を読む前に判定できる。
        """
        if _is_bidirectional(stream_id):
            info = StreamInfo(kind=_STREAM_REQUEST)
            self._streams[stream_id] = info
            return info

        # 単方向ストリームは先頭の stream type で種別が決まる
        stream_type = _decode_first_varint(data)
        if stream_type is None:
            return None
        if stream_type == SETUP_STREAM_TYPE:
            info = StreamInfo(kind=_STREAM_CONTROL)
        else:
            info = StreamInfo(kind=_STREAM_DATA, stream_type=stream_type)
        self._streams[stream_id] = info
        return info

    # ─── イベント処理 ───────────────────────────────────────

    async def _apply_events(
        self,
        events: Iterable[NativeEvent],
        *,
        request_id: int | None = None,
    ) -> None:
        """native のイベントを I/O とアプリケーションへ振り分ける。"""
        for event in events:
            if (
                event.kind == "send_on_stream"
                and event.request_id is not None
                and event.request_id in self._pending_namespace_requests
            ):
                # 状態機械が namespace request を自動拒否した。同じ request へ
                # 重ねて REQUEST_ERROR を送らないよう、拒否待ちから外す
                self._pending_namespace_requests.pop(event.request_id, None)
            # データストリームの制御は I/O を先に済ませる。アプリがイベントを観測した
            # 時点で STOP_SENDING / RESET_STREAM が送信済みであることを保証し、
            # 購読者が止めたストリームへ publisher が書き込む競合を避ける
            if event.kind in {
                "reset_data_stream",
                "stop_sending_data_stream",
                "send_padding_stream",
                "send_padding_datagram",
            }:
                await self._handle_data_control(event)
                await self._notify(self._events.on_event, event)
                continue
            # すべてのイベントを購読者へ渡す。状態機械が生成した順序のまま観測できる
            # よう、組み込みの処理より先に呼ぶ
            await self._notify(self._events.on_event, event)
            kind = event.kind
            if kind == "send_control":
                await self._send_control(event)
            elif kind == "send_request":
                await self._send_request(event, request_id)
            elif kind == "send_on_stream":
                await self._send_on_stream(event)
            elif kind == "reset_request_stream":
                await self._reset_request_stream(event)
            elif kind == "stop_sending_request_stream":
                await self._stop_sending_request_stream(event)
            elif kind == "finish_request_stream":
                await self._finish_request_stream(event)
            elif kind == "established":
                await self._notify(self._events.on_established)
            elif kind == "close":
                await self._handle_close(event)
            elif kind == "peer_closed":
                await self._handle_peer_close(event)
            elif kind == "object":
                await self._handle_object(event)
            elif kind in {
                "end_of_non_existent_range",
                "end_of_unknown_range",
                "end_of_timed_out_range",
                "end_of_gone_range",
                "end_of_group",
                "end_of_track",
            }:
                await self._notify(self._events.on_fetch_end, kind, event)
            elif kind in {"accepted", "unknown_track_alias", "discarded", "filtered_out"}:
                # データグラムの受理結果は送信側では使わない
                pass
            else:
                await self._handle_message_event(kind, event)

        # 状態機械が自動拒否しなかった namespace request を、バッチの処理後に拒否する。
        # 自動拒否は同じバッチの send_on_stream として届くため、それらは除外済みである
        pending = list(self._pending_namespace_requests.values())
        self._pending_namespace_requests.clear()
        for pending_event in pending:
            await self._reject_unsupported_namespace_request(pending_event)

    async def _send_control(self, event: NativeEvent) -> None:
        """制御ストリームへメッセージを書き込む。"""
        stream_id = self._local_control_stream_id
        if stream_id is None:
            raise MOQTError("local control stream is not open")
        await self._ops.send_stream_data(stream_id, _event_bytes(event, "data"), False)

    async def _send_request(self, event: NativeEvent, request_id: int | None) -> None:
        """新しい bidi request stream を開いてメッセージを書き込む。"""
        stream_id = await self._ops.open_bidi_stream()
        if stream_id < 0:
            raise ConnectionError("failed to open a request stream")
        # 応答メッセージは Request ID を運ばないため、ストリームとの対応を登録する
        actual_request_id = request_id if request_id is not None else event.request_id
        if actual_request_id is None:
            raise MOQTError("send_request event without a request id")
        # 応答は Python 側から report されるため、ストリームは常に応答として扱う
        self._core.register_local_request_stream(stream_id, actual_request_id)
        self._local_streams.add(stream_id)
        self._request_streams[actual_request_id] = stream_id
        self._streams[stream_id] = StreamInfo(kind=_STREAM_REQUEST, request_id=actual_request_id)
        await self._ops.send_stream_data(stream_id, _event_bytes(event, "message_data"), False)

    async def _send_on_stream(self, event: NativeEvent) -> None:
        """既存の request stream へ応答を書き込む。"""
        request_id = event.request_id
        stream_id = self._request_streams.get(request_id) if request_id is not None else None
        # 自側が開始していない request への応答は、受信ストリームをそのまま使う
        if stream_id is None:
            stream_id = self._find_incoming_request_stream(request_id)
        if stream_id is None:
            raise MOQTError(f"no request stream for request id {request_id}")
        fin = bool(event.fin)
        await self._ops.send_stream_data(stream_id, _event_bytes(event, "message_data"), fin)
        if fin:
            if request_id is not None:
                self._request_streams.pop(request_id, None)
                self._incoming_request_streams.pop(request_id, None)
            self._streams.pop(stream_id, None)

    def _find_incoming_request_stream(self, request_id: int | None) -> int | None:
        """peer から届いた request stream を Request ID から引く。

        peer の FIN を受信したあとも自側は応答を送れるため、`_streams` の登録が
        消えていても `_incoming_request_streams` から引ける (draft-ietf-moq-transport-23
        §6.4.2.2 (Graceful Request Stream Closure))。
        """
        if request_id is None:
            return None
        stream_id = self._incoming_request_streams.get(request_id)
        if stream_id is not None:
            return stream_id
        for stream_id, info in self._streams.items():
            if info.kind == _STREAM_REQUEST and info.request_id == request_id:
                return stream_id
        return None

    async def _reset_request_stream(self, event: NativeEvent) -> None:
        """request stream を RESET_STREAM で終了する。"""
        request_id = event.request_id
        stream_id = self._request_streams.pop(request_id, None) if request_id is not None else None
        if request_id is not None:
            self._incoming_request_streams.pop(request_id, None)
        if stream_id is None:
            stream_id = self._find_incoming_request_stream(request_id)
        if stream_id is None:
            return
        self._streams.pop(stream_id, None)
        with contextlib.suppress(Exception):
            await self._ops.reset_stream(stream_id, int(event.code or 0))

    async def _stop_sending_request_stream(self, event: NativeEvent) -> None:
        """request stream の受信方向へ STOP_SENDING を送る。"""
        request_id = event.request_id
        stream_id = self._request_streams.get(request_id) if request_id is not None else None
        if stream_id is None:
            stream_id = self._find_incoming_request_stream(request_id)
        if stream_id is None:
            return
        with contextlib.suppress(Exception):
            await self._ops.stop_sending(stream_id, int(event.code or 0))

    async def _finish_request_stream(self, event: NativeEvent) -> None:
        """request の送信方向を FIN で閉じる。

        自側が requester の場合は、responder が応答とその後のメッセージを送り終えて
        FIN を送ると request は完了したとみなされ、requester も送信方向を FIN で
        閉じることが SHOULD で求められている。自側が responder の場合は、PUBLISH 起点の
        subscription で peer の PUBLISH_DONE を受信した時点で自側が送るべきメッセージが
        無くなるため、送信方向を FIN で閉じる
        (draft-ietf-moq-transport-23 §6.4.2.2 (Graceful Request Stream Closure))。
        この節番号・規則は draft 由来であり、将来 draft 改定で変わる可能性がある。

        既に FIN した request では `_request_streams` からエントリが消えているため、
        何もせずに戻る。アプリが独自に FIN した後に本イベントが届く場合があり、
        I/O 層で無視することが状態機械からも要求されている。

        ピアの FIN は I/O 層が通知する。アプリコードとして解釈できない
        RESET_STREAM を受信した場合も、I/O 層が終端として扱う。
        """
        request_id = event.request_id
        stream_id = self._request_streams.pop(request_id, None) if request_id is not None else None
        if stream_id is None and request_id is not None:
            # peer が開始した request のストリームは `_streams` の登録が終端通知で
            # 消えていることがあるため、別に保持した対応から引く
            stream_id = self._incoming_request_streams.pop(request_id, None)
        if stream_id is None:
            return
        self._streams.pop(stream_id, None)
        # FIN だけを送るためペイロードは空にする
        with contextlib.suppress(Exception):
            await self._ops.send_stream_data(stream_id, b"", True)

    async def _handle_data_control(self, event: NativeEvent) -> None:
        """データストリームの制御イベントを処理する。"""
        if event.kind == "reset_data_stream":
            stream_id = event.stream_id
            if stream_id is not None:
                code = int(event.code or 0)
                if event.reliable_size is not None:
                    # RESET_STREAM_AT である。先頭 reliable_size バイトは peer へ届く
                    # (draft-ietf-moq-transport-23 §11.3.2 (Closing Subgroup Streams))。
                    # I/O 層の reset_stream は reliable size を運べないため、
                    # 状態機械の判断を記録だけして通常の reset を送る
                    logger.info(
                        "MOQT resetting stream %d with reliable size %d; "
                        "the transport does not carry the reliable size",
                        stream_id,
                        event.reliable_size,
                    )
                with contextlib.suppress(Exception):
                    await self._ops.reset_stream(stream_id, code)
                # Retained の reset では状態機械が stream の追跡を続ける。I/O 層が wire へ
                # RESET_STREAM を送ったことを通知すると、保留中の PUBLISH_DONE を送る
                # (draft-ietf-moq-transport-23 §5.2 (Delivery Timeouts and Data Reliability))。
                body = event.message or {}
                if body.get("tracking") == "retained":
                    await self._apply_events(
                        self._core.send_data_stream_closed(
                            stream_id, True, code, event.reliable_size
                        )
                    )
        elif event.kind == "stop_sending_data_stream":
            # 状態機械が受信中のデータストリームを止める判断をした。購読は生かしたまま
            # 受信方向へ STOP_SENDING を送る
            stream_id = event.stream_id
            if stream_id is not None:
                with contextlib.suppress(Exception):
                    await self._ops.stop_sending(stream_id, int(event.code or 0))
        elif event.kind == "send_padding_stream":
            length = _message_int(event, "length")
            stream_id = await self._ops.open_uni_stream()
            if stream_id >= 0:
                await self._ops.send_stream_data(
                    stream_id, moqt.encode_varint(PADDING_STREAM_TYPE) + bytes(length), True
                )
        elif event.kind == "send_padding_datagram":
            length = _message_int(event, "length")
            await self._ops.send_datagram(moqt.encode_varint(PADDING_DATAGRAM_TYPE) + bytes(length))

    async def _handle_object(self, event: NativeEvent) -> None:
        """受信したオブジェクトをアプリケーションへ通知する。"""
        acceptance = event.acceptance
        if acceptance != "accepted":
            logger.debug(
                "dropped MOQT object: stream=%s object=%s reason=%s",
                event.stream_id,
                event.object_id,
                acceptance,
            )
            return
        await self._notify(self._events.on_object, event.stream_id, event, event.data)

    async def _handle_message_event(self, kind: str, event: NativeEvent) -> None:
        """アプリケーションへ通知するイベントを振り分ける。"""
        if kind in {"request_ok", "fetch_ok"}:
            # FETCH_OK は request の応答だが、状態機械は request_ok ではなく
            # fetch_ok として通知する。どちらも待っている request を解決する。
            await self._resolve_request(event)
            await self._notify(self._events.on_request_ok, event)
        elif kind == "request_error":
            await self._reject_request(event)
            await self._notify(self._events.on_request_error, event)
        elif kind == "request_terminated":
            # 終端した request へ送るメッセージは無くなるため、送信先の対応を捨てる
            self._forget_incoming_request(event)
            await self._notify(self._events.on_request_terminated, event)
        elif kind == "request_update":
            # peer からの REQUEST_UPDATE には応答が必須である
            # (draft-ietf-moq-transport-23 §9.5 (REQUEST_UPDATE))。
            # アプリのコールバックを先に呼び、例外を送出した場合は REQUEST_ERROR で拒否する
            await self._respond_request_update(event)
        elif kind == "publish_done":
            await self._notify(self._events.on_publish_done, event)
        elif kind == "publish_state_notify":
            # 状態機械が購読の状態へ反映済みであり、応答は不要である
            # (draft-ietf-moq-transport-23 §9.10 (PUBLISH_STATE_NOTIFY))。
            # アプリが通知を観測できるようにする
            await self._notify(self._events.on_publish_state_notify, event)
        elif kind == "open_fill_fetch_stream":
            # peer が FILL_PARAMETERS 付きで購読した。fill fetch stream を開く必要がある
            # (draft-ietf-moq-transport-23 §3.4 (Fill Semantics))。
            # 状態機械が解決した実効 GROUP_ORDER を、開くストリームのエンコーダへ渡す
            if event.request_id is not None:
                self._fill_fetch_group_orders[event.request_id] = _message_int(event, "group_order")
            try:
                await self._notify(self._events.on_fill_fetch_stream, event.request_id or 0)
            finally:
                # アプリがストリームを開かなかった場合も保持し続けない
                if event.request_id is not None:
                    self._fill_fetch_group_orders.pop(event.request_id, None)
        elif kind == "goaway":
            await self._notify(self._events.on_goaway, event)
        elif kind == "goaway_drain_ready":
            # 自側が送った GOAWAY の drain が完了した。セッションを早期に閉じるかは
            # アプリの判断であるため、ここでは何もしない。アプリは on_event か
            # `goaway_drain_ready()` のポーリングで観測できる
            # (draft-ietf-moq-transport-23 §6.6.1 (Graceful Session Migration))。
            pass
        elif kind == "track_status_unsupported":
            # 応答は受領済みだが、未知の Mandatory Track Property を含むため
            # Track を利用しない。状態機械の TRACK_STATUS スナップショットが
            # "unsupported" になるため、ここでは通知だけ行う
            logger.debug(
                "TRACK_STATUS %s contains unsupported properties: %s",
                event.request_id,
                event.message.get("unsupported_property_types") if event.message else None,
            )
        elif kind in {
            "publish_namespace",
            "subscribe_namespace",
            "subscribe_tracks",
        }:
            # namespace の発見・告知機構の request である。moqt-py は relay 向けの
            # この機構を実装しないため、応答できるようストリームを登録してから
            # REQUEST_NOT_SUPPORTED で拒否する。状態機械が自動拒否する request と
            # 区別するため、拒否はイベントのバッチを処理し終えてから行う
            # (draft-ietf-moq-transport-23 §1.6 (Modularity) /
            # §9.13 (PUBLISH_NAMESPACE) / §9.14 (SUBSCRIBE_NAMESPACE) /
            # §9.17 (SUBSCRIBE_TRACKS))。
            self._remember_incoming_request(event)
            if event.request_id is not None:
                self._pending_namespace_requests[event.request_id] = event
        elif kind in {
            "namespace",
            "namespace_done",
            "publish_skipped",
            "subscribe_tracks_updated",
            "subscribe_tracks_terminated",
        }:
            # SUBSCRIBE_NAMESPACE / SUBSCRIBE_TRACKS の応答 stream で届く通知である。
            # moqt-py は自側からこれらの要求を送らないため、受信しても状態の変更は無い
            # (draft-ietf-moq-transport-23 §9.15 (NAMESPACE) /
            # §9.16 (NAMESPACE_DONE) / §9.18 (PUBLISH_SKIPPED))。SUBSCRIBE_TRACKS の
            # 更新と終了の通知も、受理しない要求に紐づくため観測だけ行う。
            logger.debug("MOQT namespace notification received: %s", kind)
        elif kind in {
            "subscribe",
            "publish",
            "fetch",
            "track_status",
        }:
            # peer から届いた request は、そのストリームを応答用に登録しておく
            self._remember_incoming_request(event)
            await self._notify(self._events.on_request, event)
        else:
            logger.warning("unhandled MOQT event: %s", kind)

    async def _reject_unsupported_namespace_request(self, event: NativeEvent) -> None:
        """namespace の発見・告知 request を REQUEST_NOT_SUPPORTED で拒否する。

        moqt-py は relay 向けの namespace の発見・告知機構を実装しない。状態機械が
        自動拒否した request は `_apply_events` が除外するため、ここへ届くのは
        アプリ側で拒否する必要がある request だけである
        (draft-ietf-moq-transport-23 §9.13 - §9.17)。
        """
        request_id = event.request_id
        if request_id is None:
            return
        await self.send_request_error(
            request_id,
            moqt.REQUEST_NOT_SUPPORTED,
            f"{event.kind} is not supported",
        )

    async def _respond_request_update(self, event: NativeEvent) -> None:
        """受信した REQUEST_UPDATE へ応答する。

        アプリのコールバックが例外を送出した場合は REQUEST_ERROR で拒否する。
        それ以外はパラメータを付けずに REQUEST_OK で受け入れる。

        REQUEST_UPDATE_OK で許可されるパラメータは EXPIRES と LARGEST_OBJECT だけ
        である (moqt-rs の `REQUEST_UPDATE_OK_ALLOWED_PARAMS`)。
        """
        request_id = event.request_id
        if request_id is None:
            logger.warning("REQUEST_UPDATE without a request id was ignored")
            return
        callback = self._events.on_request_update
        if callback is not None:
            # 拒否の意思表示はコールバックの例外で表す。_notify は例外を握り潰すため
            # ここでは直接呼び出す
            try:
                await callback(event)
            except Exception:
                logger.exception("the application rejected a REQUEST_UPDATE")
                await self.send_request_error(
                    request_id, moqt.REQUEST_NOT_SUPPORTED, "update rejected"
                )
                return
        await self.send_request_ok(request_id)

    def _remember_incoming_request(self, event: NativeEvent) -> None:
        """peer から届いた request のストリームを Request ID から引けるようにする。"""
        stream_id = event.stream_id
        if stream_id is None or event.request_id is None:
            return
        self._incoming_request_streams[event.request_id] = stream_id
        info = self._streams.get(stream_id)
        if info is None:
            self._streams[stream_id] = StreamInfo(kind=_STREAM_REQUEST, request_id=event.request_id)
            return
        info.request_id = event.request_id

    def _forget_incoming_request(self, event: NativeEvent) -> None:
        """終端した peer 起点 request の送信先の対応を捨てる。"""
        request_id = event.request_id
        if request_id is None:
            return
        stream_id = self._incoming_request_streams.pop(request_id, None)
        if stream_id is not None:
            self._streams.pop(stream_id, None)

    async def _resolve_request(self, event: NativeEvent) -> None:
        """自側が待っている request の応答を解決する。"""
        request_id = event.request_id
        if request_id is None:
            return
        pending = self._pending_requests.pop(request_id, None)
        if pending is not None and not pending.future.done():
            pending.future.set_result(event)

    async def _reject_request(self, event: NativeEvent) -> None:
        """自側が待っている request の失敗を解決する。"""
        request_id = event.request_id
        if request_id is None:
            return
        pending = self._pending_requests.pop(request_id, None)
        if pending is None or pending.future.done():
            return
        body = event.message or {}
        pending.future.set_exception(
            MOQTError(f"request {request_id} failed: {body.get('error_code')} {body.get('reason')}")
        )

    async def _handle_close(self, event: NativeEvent) -> None:
        """セッション終了を処理する。

        状態機械がセッションを閉じた場合 (プロトコル違反など) は、peer が失敗に気づけるよう
        WebTransport session も終了コードと理由付きで閉じる。既に閉じている場合
        (`Runtime.close` からの経路) は何もしない。
        """
        code = int(event.code or 0)
        reason = str(event.reason or "")
        logger.debug("MOQT session closed: code=%s reason=%s", code, reason)
        if self._closed:
            return
        await self._finish_session(code, reason)
        # 状態機械が閉じたセッションは、peer が終了コードと理由を観測できるよう
        # トランスポートでも閉じる。peer 起点の終了ではトランスポート側が no-op になる
        await self._ops.close(code, reason)

    async def _handle_peer_close(self, event: NativeEvent) -> None:
        """peer 起点のセッション終了を処理する。

        transport は既に閉じているため、終了コードを送り返さない。終了コードと理由は
        transport が観測した値をそのまま保持する
        (draft-ietf-moq-transport-23 §12.2 (Session Termination Codes))。
        """
        code = int(event.code or 0)
        reason = str(event.reason or "")
        logger.debug("MOQT peer closed the session: code=%s reason=%s", code, reason)
        await self._finish_session(code, reason)

    async def _finish_session(self, code: int, reason: str) -> None:
        """セッションを終了状態にし、待ち合わせとアプリケーションへ通知する。"""
        if self._closed:
            return
        self._closed = True
        # セッションが終了すると購読が確定することはないため、保持を捨てる
        self._pending_datagrams.clear()
        for pending in self._pending_requests.values():
            if not pending.future.done():
                pending.future.set_exception(SessionClosedError(code, reason))
        self._pending_requests.clear()
        await self._notify(self._events.on_close, code, reason)

    async def _apply_events_or_cancel(self, error: Exception) -> bool:
        """受信 API がエラーを返したときに、積まれた cancel のイベントを処理する。

        Malformed Track (draft-ietf-moq-transport-23 §12.1 (Malformed Tracks)) の検出は
        購読単位の cancel であり、状態機械は該当の request を終端してからエラーを返す。
        セッションは閉じないため、I/O 層がエラーだけを見て接続の失敗として扱うと、
        終端 (RESET_STREAM / STOP_SENDING / 購読終了) のイベントが取り残される。

        積まれたイベントを処理し、セッションが `Established` のままなら `True` を返す。
        セッションが閉じた場合は `False` を返すので、呼び出し元が失敗をアプリへ伝える。
        """
        await self._apply_events(self._core.drain_pending_events())
        if self._core.established:
            logger.debug("MOQT receive was rejected while the session stays established: %s", error)
            return True
        return False

    async def _notify(self, callback: Callable[..., Awaitable[None]] | None, *args: object) -> None:
        """コールバックを 1 回呼ぶ。例外はタスクエラーとして通知する。"""
        if callback is None:
            return
        try:
            await callback(*args)
        except Exception as error:
            logger.exception("MOQT callback failed")
            if self._on_task_error is not None:
                await self._on_task_error(error)


# ─── エンコード補助 ─────────────────────────────────────────
#
# 制御メッセージは moqt-rs がエンコードするが、データストリームのヘッダと
# オブジェクトは I/O 層が組み立てる。
# - Subgroup Header と Subgroup Object: draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header)
# - Object Datagram: draft-ietf-moq-transport-23 §11.2.1 (Object Datagram)


def _event_bytes(event: NativeEvent, key: str) -> bytes:
    """イベントのバイト列属性を取り出す。"""
    if key == "data":
        value = event.data
    elif key == "message_data":
        value = event.message_data
    else:
        raise MOQTError(f"unknown byte attribute: {key}")
    if value is None:
        raise MOQTError(f"event {event.kind} has no {key}")
    return value


def _message_int(event: NativeEvent, key: str) -> int:
    """イベントのメッセージ本体から整数を取り出す。"""
    body = event.message
    if body is None:
        raise MOQTError(f"event {event.kind} has no message body")
    value = body.get(key)
    if not isinstance(value, int):
        raise MOQTError(f"event {event.kind} has no integer field {key}")
    return value


def _to_milliseconds(seconds: float) -> int:
    """秒をミリ秒の整数へ変換する。

    状態機械はミリ秒で期限を判定する。0 以下の値は期限を即時にするため、
    呼び出し側の意図しない設定を避けて 1 ms を下限にする。
    """
    return max(1, round(seconds * 1000))


def _now_milliseconds() -> int:
    """状態機械へ渡す単調増加ミリ秒時刻を返す。

    状態機械は時計を持たないため、期限の判定時刻は I/O 層が渡す。イベントループの
    時刻を基準にすることで、tick の間隔と期限の比較が同じ時計になる。
    """
    return int(asyncio.get_running_loop().time() * 1000)


def _is_bidirectional(stream_id: int) -> bool:
    """QUIC のストリーム ID が双方向ストリームを表すかを返す。

    RFC 9000 §2.1: 下位 2 ビットの bit1 が 0 なら双方向、1 なら単方向である。
    """
    return stream_id & 0b10 == 0


def _decode_first_varint(data: bytes) -> int | None:
    """先頭の vi64 の値だけを返す。途中で切れている場合は `None` を返す。

    vi64 のデコードは `moqt.moqt` が担う。ストリーム種別の判定では値だけが必要で、
    未完成かどうかは `None` で表す。
    """
    decoded = moqt.decode_varint_prefix(data)
    return None if decoded is None else decoded[0]


def _resolve_subgroup_id_mode(subgroup_id: int | None, subgroup_id_mode: str | None) -> str:
    """Subgroup ID のエンコードモードを確定する。

    モードを省略した場合は `subgroup_id` の有無から決める。モードと `subgroup_id` の
    組み合わせが不正な場合は `MOQTError` を送出する
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。
    """
    if subgroup_id_mode is None:
        return SUBGROUP_ID_MODE_EXPLICIT if subgroup_id is not None else SUBGROUP_ID_MODE_ZERO
    if subgroup_id_mode == SUBGROUP_ID_MODE_ZERO:
        if subgroup_id is not None:
            raise MOQTError("subgroup id must be omitted when the mode is zero")
        return subgroup_id_mode
    if subgroup_id_mode == SUBGROUP_ID_MODE_FIRST_OBJECT_ID:
        if subgroup_id is not None:
            raise MOQTError("subgroup id must be omitted when the mode is first_object_id")
        return subgroup_id_mode
    if subgroup_id_mode == SUBGROUP_ID_MODE_EXPLICIT:
        if subgroup_id is None:
            raise MOQTError("subgroup id is required when the mode is explicit")
        return subgroup_id_mode
    raise MOQTError(f"unknown subgroup id mode: {subgroup_id_mode}")


def _subgroup_type_byte(
    has_properties: bool,
    subgroup_id_mode: str,
    end_of_group: bool,
    default_priority: bool,
    first_object: bool = False,
) -> int:
    """subgroup ヘッダの type byte を組み立てる (draft-ietf-moq-transport-23 §11.3.1)。

    bit 4 (0x10) は常に 1 でなければならない。SUBGROUP_ID_MODE は bits 1-2
    (mask 0x06) の 2 bit であり、`zero` は 0b00、`first_object_id` は 0b01、
    `explicit` は 0b10 を置く。0b11 は将来のために予約されている。
    """
    type_byte = 0x10
    if has_properties:
        type_byte |= 0x01
    if subgroup_id_mode == SUBGROUP_ID_MODE_FIRST_OBJECT_ID:
        # SUBGROUP_ID_MODE = 0b01 (Subgroup ID は最初の Object ID)
        type_byte |= 0x02
    elif subgroup_id_mode == SUBGROUP_ID_MODE_EXPLICIT:
        # SUBGROUP_ID_MODE = 0b10 (Subgroup ID フィールドが存在する)
        type_byte |= 0x04
    if end_of_group:
        type_byte |= 0x08
    if default_priority:
        type_byte |= 0x20
    if first_object:
        type_byte |= 0x40
    return type_byte


def _encode_subgroup_header(
    track_alias: int,
    group_id: int,
    subgroup_id: int | None,
    publisher_priority: int | None,
    *,
    subgroup_id_mode: str = SUBGROUP_ID_MODE_ZERO,
    has_properties: bool = False,
    end_of_group: bool = False,
) -> bytes:
    """subgroup ヘッダをエンコードする (draft-ietf-moq-transport-23 §11.3.1)。

    Subgroup ID フィールドを書くのは `explicit` モードだけである。
    """
    type_byte = _subgroup_type_byte(
        has_properties=has_properties,
        subgroup_id_mode=subgroup_id_mode,
        end_of_group=end_of_group,
        default_priority=publisher_priority is None,
    )
    header = bytearray()
    header += moqt.encode_varint(type_byte)
    header += moqt.encode_varint(track_alias)
    header += moqt.encode_varint(group_id)
    if subgroup_id_mode == SUBGROUP_ID_MODE_EXPLICIT:
        if subgroup_id is None:
            raise MOQTError("explicit subgroup id mode requires a subgroup id")
        header += moqt.encode_varint(subgroup_id)
    if publisher_priority is not None:
        header.append(publisher_priority)
    return bytes(header)


def _object_status_to_write(status: int | None, payload: bytes) -> int | None:
    """Object Status フィールドに書く値を決める。

    ペイロード長 0 のオブジェクトは Object Status を明示しなければならない。
    非 0 長のオブジェクトは Normal 以外の status を持てない
    (draft-ietf-moq-transport-23 §11.1.1 (Object Status))。

    Returns:
        書くべき status。フィールドを書かない場合は `None`。
    """
    if status is None:
        return None if payload else moqt.OBJECT_STATUS_NORMAL
    if status not in (
        moqt.OBJECT_STATUS_NORMAL,
        moqt.OBJECT_STATUS_END_OF_GROUP,
        moqt.OBJECT_STATUS_END_OF_TRACK,
    ):
        raise MOQTError(f"unknown object status: {status:#x}")
    if payload:
        if status != moqt.OBJECT_STATUS_NORMAL:
            raise MOQTError(
                f"object status {status:#x} requires an empty payload, got {len(payload)} bytes"
            )
        # Normal は非 0 長のオブジェクトでは暗黙でありフィールドを書かない
        return None
    return status


def _properties_content(properties_data: bytes) -> bytes:
    """Properties ブロックから `Properties Length` を外して内容だけを返す。

    ワイヤ上のオブジェクトは `Properties Length | Key-Value-Pairs` を持つ
    (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。`ObjectProperties.encode`
    が返す値はこの全体であるため、オブジェクトへ書き込むときは長さ部分を分離する。

    宣言長が後続バイト数と一致しないブロックは解釈できない。長さを付け直すと呼び出し側が
    渡したバイト列と wire が食い違うため、黙って作り直さずに拒否する。
    この節番号・規則は draft 由来であり将来の改訂で変更されうる。
    """
    try:
        length, consumed = moqt.decode_varint(properties_data)
    except ValueError as error:
        # 空のブロックや途中で切れた Properties Length もここで拒否する
        raise MOQTError(f"properties length is malformed: {error}") from error
    actual = len(properties_data) - consumed
    if length != actual:
        raise MOQTError(
            f"properties length {length} does not match the actual data length {actual}"
        )
    return properties_data[consumed:]


def _properties_blob(properties_data: bytes) -> bytes:
    """Properties ブロックを `Properties Length | Key-Value-Pairs` の形へ整える。

    状態機械へ渡すバイト列と wire へ書くバイト列を同じにするために使う。
    渡す値は `Properties Length` を含む生バイト列でなければならず、宣言長と
    実データ長が一致しない場合は `MOQTError` になる
    (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
    """
    content = _properties_content(properties_data)
    return moqt.encode_varint(len(content)) + content


def _encode_subgroup_object(
    object_id_delta: int,
    payload: bytes,
    status: int | None = None,
    properties_bytes: bytes | None = None,
) -> bytes:
    """subgroup オブジェクトをエンコードする。

    `object_id_delta` は最初のオブジェクトでは絶対値、以降は
    `(今回の Object ID) - (前回の Object ID) - 1` である
    (draft-ietf-moq-transport-23 §11.3.1 (Subgroup Header))。

    `properties_bytes` は `Properties Length | Key-Value-Pairs` の形である。
    省略した場合は Properties を書かない。
    """
    written = _object_status_to_write(status, payload)
    body = bytearray()
    body += moqt.encode_varint(object_id_delta)
    if properties_bytes is not None:
        # オブジェクトは `Properties Length | Key-Value-Pairs` の順に書く
        # (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
        body += properties_bytes
    body += moqt.encode_varint(len(payload))
    if written is None:
        body += payload
    else:
        body += moqt.encode_varint(written)
    return bytes(body)


def _encode_object_datagram(
    track_alias: int,
    group_id: int,
    object_id: int,
    payload: bytes,
    publisher_priority: int | None,
    *,
    properties_bytes: bytes | None = None,
    end_of_group: bool = False,
    status: int | None = None,
) -> bytes:
    """オブジェクトデータグラムをエンコードする (draft-ietf-moq-transport-23 §11.2.1)。

    フィールドの並びは Type Flags、Track Alias、Group ID、Object ID である。
    bit 4 は未定義であり、設定してはならない。Object ID が 0 の場合は
    ZERO_OBJECT_ID bit を立てて Object ID フィールドを省略する。

    `properties_bytes` は `Properties Length | Key-Value-Pairs` の形である。
    省略した場合は Properties を書かない。

    draft の MUST に反する組み合わせは wire を組み立てる前に `MOQTError` で拒否する。
    この節番号・規則は draft 由来であり将来の改訂で変更されうる。
    """
    written = _object_status_to_write(status, payload)
    # STATUS と END_OF_GROUP を同時に指定すると無効な Type 値になる
    # (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
    if written is not None and end_of_group:
        raise MOQTError("STATUS and END_OF_GROUP cannot both be set")
    if properties_bytes is not None:
        length, _ = moqt.decode_varint(properties_bytes)
        # データグラムは Properties Length = 0 を持てない。Properties を付けるなら
        # 1 バイト以上の内容が要る (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
        if length == 0:
            raise MOQTError(
                "datagram properties length 0 is invalid when the PROPERTIES bit is set"
            )
        # 非 Normal status のオブジェクトは Properties を持てない
        # (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
        if written is not None and written != moqt.OBJECT_STATUS_NORMAL:
            raise MOQTError("properties on non-Normal status object is not allowed")
    type_byte = 0x00
    if properties_bytes is not None:
        type_byte |= 0x01
    if end_of_group:
        type_byte |= 0x02
    # Object ID が 0 の場合はフィールドを省略できる
    if object_id == 0:
        type_byte |= 0x04
    if publisher_priority is None:
        type_byte |= 0x08
    if written is not None:
        # データグラムはペイロード長を持たないため、Object Status を運ぶ場合は
        # STATUS bit を立ててペイロードが無いことを示す
        # (draft-ietf-moq-transport-23 §11.2.1 (Object Datagram))。
        type_byte |= 0x20
    datagram = bytearray()
    datagram += moqt.encode_varint(type_byte)
    datagram += moqt.encode_varint(track_alias)
    datagram += moqt.encode_varint(group_id)
    if object_id != 0:
        datagram += moqt.encode_varint(object_id)
    if publisher_priority is not None:
        datagram.append(publisher_priority)
    if properties_bytes is not None:
        # データグラムは `Properties Length | Key-Value-Pairs` を書く
        # (draft-ietf-moq-transport-23 §11.1.2 (Object Properties))。
        datagram += properties_bytes
    if written is None:
        datagram += payload
    else:
        datagram += moqt.encode_varint(written)
    return bytes(datagram)
