# Copyright 2024 Helmut Grohne <helmut@subdivi.de>
# SPDX-License-Identifier: LGPL-2.0-or-later

"""asyncio and protocol level varlink functionality."""

import asyncio
import collections
import collections.abc
import errno
import functools
import json
import logging
import os
import socket
import typing
import warnings

from .types import (
    FileDescriptor,
    FileDescriptorArray,
    HasFileno,
    HasFilenoAndClose,
    JSONObject,
    override,
)


_logger = logging.getLogger("asyncvarlink.protocol")


_SENTINEL = object()


class VarlinkBaseProtocol(asyncio.BaseProtocol):
    """An asyncio protocol that provides the interface expected by
    VarlinkTransport, but does not actually implement any of the wire protocol.
    The typical data_received used by other streaming protocols is replaced
    with message_received.
    """

    def message_received(
        self, data: bytes, fds: FileDescriptorArray | None
    ) -> None:
        """Called when the transport received new data. The data can be
        accompanied by open file descriptors. The caller will release the fds
        array and all contained file descriptors that have not been taken
        (FileDescriptorArray.take) once message_received returns None. Life
        time of fds can be extended by adding a reference prior to returning.
        """

    def eof_received(self) -> None:
        """Callback for signalling the end of messages on the receiving side.
        The default implementation does nothing. Same as Protocol.eof_received.
        """


def _check_socket(thing: socket.socket | int | HasFileno) -> HasFilenoAndClose:
    """Attempt to upgrade a file descriptor into a socket object if it happens
    to be a socket.
    """
    if isinstance(thing, socket.socket):
        return thing
    if not hasattr(thing, "fileno"):
        if not isinstance(thing, int):
            raise TypeError("not a file descriptor")
        thing = FileDescriptor(thing)
    elif not hasattr(thing, "close"):
        thing = FileDescriptor(thing)
    elif typing.TYPE_CHECKING:
        # In principle, it could be an incompatible close method, so mypy
        # rejects this otherwise.
        thing = typing.cast(HasFilenoAndClose, thing)
    try:
        sock = socket.socket(fileno=thing.fileno())
    except OSError as err:
        if err.errno == errno.ENOTSOCK:
            return thing
        raise
    if sock.type != socket.SOCK_STREAM:
        raise ValueError("the given socket is not SOCK_STREAM")
    return sock


def varlink_boundaries(data: bytes) -> list[int]:
    """Return the lengths of message chunks for the varlink protocol in the
    supplied data.
    """
    parts = data.split(b"\0")
    if parts:
        # If data ends with a nul byte, we are popping an empty string.
        # Otherwise, the incomplete chunk is popped.
        parts.pop()
    return [len(part) + 1 for part in parts]


_BLOCKING_ERRNOS = frozenset((errno.EWOULDBLOCK, errno.EAGAIN))


# pylint: disable=too-many-instance-attributes  # Yes, we need them all
class VarlinkTransport(asyncio.BaseTransport):
    """A specialized asyncio Transport class for use with varlink and file
    descriptor passing. As such, it provides send_message rather than write
    and expects the protocol class to provide message_received rather than
    read. It also allows sending and receiving to happen on different file
    descriptors to facilitate use with stdin and stdout pipes.
    """

    MAX_RECV_FDS = 1024
    """The maximum number of file descriptors that will be expected in a single
    varlink message.
    """

    RECV_BUFFER_SIZE = 4096
    """The buffer size used for receiving message data."""

    closed_future: asyncio.Future[None]
    """A future that becomes ready once the transport is closed."""

    # pylint: disable=too-many-arguments  # Yes, we need five arguments.
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        recvfd: socket.socket | int | HasFileno,
        sendfd: socket.socket | int | HasFileno,
        protocol: VarlinkBaseProtocol,
        extra: collections.abc.Mapping[str, typing.Any] | None = None,
        *,
        boundary_predictor: (
            collections.abc.Callable[[bytes], list[int]] | None
        ) = varlink_boundaries,
    ):
        super().__init__(extra)
        self._loop = loop
        self._recvfd: HasFilenoAndClose | None = _check_socket(recvfd)
        self._boundary_predictor = boundary_predictor
        self._peeked_boundaries: list[int] = []
        if isinstance(self._recvfd, socket.socket):
            if boundary_predictor is None:
                self._handle_read = self._handle_read_socket
            else:
                self._handle_read = self._handle_read_socket_peek
        else:
            self._handle_read = self._handle_read_fd
        self._paused = True
        os.set_blocking(self._recvfd.fileno(), False)
        self._sendfd: HasFilenoAndClose | None
        if recvfd is sendfd:
            self._sendfd = self._recvfd
        else:
            self._sendfd = _check_socket(sendfd)
            os.set_blocking(self._sendfd.fileno(), False)
        if isinstance(self._sendfd, socket.socket):
            self._do_write = self._do_write_socket
        else:
            self._do_write = self._do_write_fd
        # Using a deque as we only do end operations and those become O(1).
        self._sendqueue: collections.deque[
            tuple[
                list[bytes],  # data to be sent
                list[int],  # file descriptors to be sent
                asyncio.Future[None],  # completion notification
            ]
        ]
        self._sendqueue = collections.deque()
        self._closing = False
        self.set_protocol(protocol)
        self._loop.call_soon(self._protocol.connection_made, self)
        self._loop.call_soon(self._resume_reading)
        self.closed_future = self._loop.create_future()

    @override
    def set_protocol(self, protocol: asyncio.BaseProtocol) -> None:
        assert isinstance(protocol, VarlinkBaseProtocol)
        self._protocol = protocol

    @override
    def get_protocol(self) -> VarlinkBaseProtocol:
        return self._protocol

    def _close_receiver(self, exc: Exception | None = None) -> None:
        """Close the receiving side. Without an exception, the connection is
        lost only once both sides are closed, so the peer may half-close it.
        An exception means the peer is gone, so the connection is lost now
        and the protocol is told why.
        """
        if self._recvfd is None:
            return
        loose_connection = False
        if self._sendfd is None or exc is not None:
            loose_connection = not self._closing
            self._closing = True
        if not self._paused:
            self._loop.remove_reader(self._recvfd)
        if (
            self._sendfd is None
            or self._recvfd.fileno() != self._sendfd.fileno()
        ):
            self._recvfd.close()
        self._recvfd = None
        if loose_connection:
            self._loop.call_soon(self._connection_lost, exc)

    def _sock_receive_fds(self, size: int) -> int:
        assert isinstance(self._recvfd, socket.socket)
        try:
            msg, fds, _flags, _addr = socket.recv_fds(
                self._recvfd, size, self.MAX_RECV_FDS
            )
        except OSError as err:
            if err.errno in _BLOCKING_ERRNOS:
                return 0
            _logger.debug(
                "%r: reading from socket failed", self, exc_info=True
            )
            self._close_receiver(err)
            return 0
        if msg:
            ownedfds = FileDescriptorArray(_SENTINEL, fds) if fds else None
            try:
                self._protocol.message_received(msg, ownedfds)
            finally:
                if ownedfds:
                    ownedfds.release(_SENTINEL)
        else:
            for fd in fds:
                os.close(fd)
            self._loop.remove_reader(self._recvfd)
            self._loop.call_soon(self._eof_received)
        return len(msg)

    def _handle_read_socket(self) -> None:
        self._sock_receive_fds(self.MAX_RECV_FDS)

    def _handle_read_socket_peek(self) -> None:
        assert isinstance(self._recvfd, socket.socket)
        assert self._boundary_predictor is not None

        while True:
            if self._peeked_boundaries:
                received = self._sock_receive_fds(self._peeked_boundaries[0])
                if received:
                    self._peeked_boundaries[0] -= received
                    if self._peeked_boundaries[0] <= 0:
                        del self._peeked_boundaries[0]
                else:
                    break
            else:
                # In order to correctly associate fds with data, we must first
                # figure out message boundaries and then receive appropriately
                # sized chunks.
                try:
                    data = self._recvfd.recv(
                        self.RECV_BUFFER_SIZE, socket.MSG_PEEK
                    )
                except OSError as err:
                    if err.errno in _BLOCKING_ERRNOS:
                        return
                    _logger.debug(
                        "%r: peeking at socket failed", self, exc_info=True
                    )
                    self._close_receiver(err)
                    return
                self._peeked_boundaries = self._boundary_predictor(data)
                if not self._peeked_boundaries:
                    self._peeked_boundaries.append(self.RECV_BUFFER_SIZE)

    def _handle_read_fd(self) -> None:
        assert self._recvfd is not None
        try:
            data = os.read(self._recvfd.fileno(), self.RECV_BUFFER_SIZE)
        except OSError as err:
            if err.errno in _BLOCKING_ERRNOS:
                return
            _logger.debug(
                "%r: reading from socket failed", self, exc_info=True
            )
            self._close_receiver(err)
            return
        if data:
            self._protocol.message_received(data, None)
        else:
            self._loop.remove_reader(self._recvfd)
            self._loop.call_soon(self._eof_received)

    def pause_reading(self) -> None:
        """Pause receiving messages. No data will be passed to the protocol's
        message_received() method until resume_reading is called.
        """
        if self._closing or self._recvfd is None or self._paused:
            return
        self._paused = True
        self._loop.remove_reader(self._recvfd)

    def pause_receiving(self) -> None:
        """Deprecated alias of pause_reading."""
        warnings.warn(
            "method renamed to pause_reading",
            DeprecationWarning,
            stacklevel=2,
        )
        self.pause_reading()

    def _resume_reading(self) -> None:
        if self._closing or self._recvfd is None or not self._paused:
            return
        self._paused = False
        self._loop.add_reader(self._recvfd, self._handle_read)

    def resume_reading(self) -> None:
        """Resume receiving messages. Received messages will be passed to the
        protocol's message_received method again.
        """
        if self._closing or self._recvfd is None or not self._paused:
            return
        self._loop.call_soon(self._resume_reading)

    def resume_receiving(self) -> None:
        """Deprecated alias of resume_reading."""
        warnings.warn(
            "method renamed to resume_reading",
            DeprecationWarning,
            stacklevel=2,
        )
        self.resume_reading()

    def send_message(
        self, data: bytes, fds: list[int] | None = None
    ) -> asyncio.Future[None]:
        """Enqueue the given data and file descriptors for sending. In case
        file descriptors are provided, they will be delivered combined using
        sendmsg. Otherwise, messages may be concatenated. The returned future
        will be done when the message has been sent. The given file descriptors
        should remain open until then and the responsibility for closing them
        remains with the caller.
        """
        if self._do_write is self._do_write_fd and fds:
            raise ValueError("cannot send fds on non-socket transport")
        if fds is None:
            fds = []
        if self._closing or self._sendfd is None:
            _logger.warning("%r: attempt to write to closed transport", self)
            fut = self._loop.create_future()
            fut.set_exception(BrokenPipeError())
            return fut
        if self._sendqueue:
            lastitem = self._sendqueue[-1]
            if lastitem[1] or fds:
                fut = self._loop.create_future()
                self._sendqueue.append(([data], fds, fut))
            else:
                fut = lastitem[2]
                lastitem[0].append(data)
        else:
            fut = self._loop.create_future()
            self._sendqueue.append(([data], fds, fut))
            self._loop.call_soon(
                self._loop.add_writer, self._sendfd, self._handle_write
            )
        return fut

    def _fail_sendqueue(self) -> None:
        while self._sendqueue:
            _, _, fut = self._sendqueue.popleft()
            fut.set_exception(BrokenPipeError())

    def _close_sender(self) -> None:
        if self._sendfd is None:
            return
        self._loop.remove_writer(self._sendfd)
        loose_connection = False
        if self._recvfd is None:
            loose_connection = not self._closing
            self._closing = True
        if (
            self._recvfd is None
            or self._recvfd.fileno() != self._sendfd.fileno()
        ):
            self._sendfd.close()
        self._sendfd = None
        if loose_connection:
            self._loop.call_soon(self._connection_lost)

    def _handle_write(self) -> None:
        assert self._sendfd is not None
        while self._sendqueue:
            data, fds, fut = self._sendqueue.popleft()
            try:
                sent = self._do_write(data, fds)
            except OSError as err:
                if err.errno in _BLOCKING_ERRNOS:
                    self._sendqueue.appendleft((data, fds, fut))
                else:
                    _logger.debug("%r: sending failed", self, exc_info=True)
                    self._close_sender()
                    fut.set_exception(err)
                    self._fail_sendqueue()
                return
            while sent > 0:
                assert data
                if sent >= len(data[0]):
                    sent -= len(data.pop(0))
                else:
                    data[0] = data[0][sent:]
                    sent = 0
            if data:
                self._sendqueue.appendleft((data, [], fut))
            else:
                fut.set_result(None)
        if not self._sendqueue:
            if self._closing:
                self._close_sender()
            else:
                self._loop.remove_writer(self._sendfd)

    def _do_write_socket(self, data: list[bytes], fds: list[int]) -> int:
        assert isinstance(self._sendfd, socket.socket)
        if fds:
            return socket.send_fds(self._sendfd, data, fds)
        return self._sendfd.sendmsg(data)

    def _do_write_fd(self, data: list[bytes], fds: list[int]) -> int:
        assert not fds
        assert self._sendfd is not None
        return os.writev(self._sendfd.fileno(), data)

    def _eof_received(self) -> None:
        try:
            self._protocol.eof_received()
        finally:
            self._close_receiver()

    def _connection_lost(self, exc: Exception | None = None) -> None:
        assert self._closing
        try:
            self._protocol.connection_lost(exc)
        finally:
            self._close_receiver()
            if not self._sendqueue:
                self._close_sender()
            self.closed_future.set_result(None)

    @override
    def close(self) -> None:
        if not self._closing:
            self._closing = True
            self._loop.call_soon(self._connection_lost)

    @override
    def is_closing(self) -> bool:
        return self._closing

    def abort(self) -> None:
        """Close the transport immediately.

        In addition to closing, queued transfers will be cancelled.
        """
        self.close()
        self._fail_sendqueue()
        # Will soon call self._connection_lost, which immediately closes both
        # fds as the _sendqueue is now empty.


_JSONEncoder = json.JSONEncoder(allow_nan=False, separators=(",", ":"))


class VarlinkProtocol(VarlinkBaseProtocol):
    """An asyncio protocol that provides message_received() rather than
    data_received() to accommodate passed file descriptors.
    """

    def __init__(self) -> None:
        self._recv_buffer = b""
        self._consumer_queue: collections.deque[
            tuple[
                # A closure for invoking the next consumer
                collections.abc.Callable[[], asyncio.Future[None] | None],
                # An optional future that should be notified when the consumer
                # is done consuming (i.e. the future it returned is completed
                # or it returned None or raised an exception).
                asyncio.Future[None] | None,
            ]
        ] = collections.deque()
        self._transport: VarlinkTransport | None = None

    @override
    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, VarlinkTransport)
        self._transport = transport

    @override
    def message_received(
        self, data: bytes, fds: FileDescriptorArray | None
    ) -> None:
        """Handle incoming data by parsing the low-level part of the varlink
        protocol. Pass on received data via request_received.
        """
        parts = data.split(b"\0")
        if self._recv_buffer:
            parts[0] = self._recv_buffer + parts[0]
        self._recv_buffer = parts.pop()
        loop = asyncio.get_running_loop()
        processing = bool(self._consumer_queue)
        for reqdata in parts:
            fut = None
            if fds:
                fut = loop.create_future()
                fds.reference_until_done(fut)
            call: collections.abc.Callable[[], asyncio.Future[None] | None]
            try:
                obj = json.loads(reqdata)
            except json.decoder.JSONDecodeError as err:
                _logger.warning("received invalid JSON", exc_info=True)
                call = functools.partial(
                    self.error_received, err, reqdata, fds
                )
            else:
                if isinstance(obj, dict):
                    call = functools.partial(self.request_received, obj, fds)
                else:
                    _logger.warning("received non-object message")
                    call = functools.partial(
                        self.error_received,
                        TypeError("received JSON value is not an object"),
                        reqdata,
                        fds,
                    )
            self._consumer_queue.append((call, fut))
            if not processing:
                loop.call_soon(self._process_queue, None)
                processing = True
            fds = None

    def _process_queue(self, fut: asyncio.Future[None] | None) -> None:
        if fut is not None:
            assert fut.done()
            exc = fut.exception()
            if exc is not None:
                _logger.error(
                    "unhandled exception in future from request_received",
                    exc_info=exc,
                )
            fut = None
        if not self._consumer_queue:
            if self._transport is not None:
                self._transport.resume_reading()
            return
        consume, notify = self._consumer_queue.popleft()
        try:
            fut = consume()
        except Exception as exception:
            _logger.error(
                "unhandled exception from request_received or error_received",
                exc_info=exception,
            )
            raise
        finally:
            if notify is not None:
                notify.set_result(None)
            if fut is not None and fut.done():
                exc = fut.exception()
                if exc is not None:
                    _logger.error(
                        "unhandled exception in future from request_received",
                        exc_info=exc,
                    )
                fut = None
            if fut is None:
                # If the consumer finishes immediately, skip back pressure
                # via pause_reading as that typically incurs two syscalls.
                if self._consumer_queue:
                    asyncio.get_running_loop().call_soon(
                        self._process_queue, None
                    )
                elif self._transport is not None:
                    self._transport.resume_reading()
            else:
                fut.add_done_callback(self._process_queue)
                if self._transport is not None:
                    self._transport.pause_reading()

    def request_received(
        self, obj: JSONObject, fds: FileDescriptorArray | None
    ) -> asyncio.Future[None] | None:
        """Handle an incoming varlink request or response object together with
        associated file descriptors. If the handler returns a future, further
        processing will be delayed until the future is done. Once the function
        returns None, the fds will be released unless its life time has been
        extended by adding another referee.
        """
        raise NotImplementedError

    # pylint: disable=unused-argument  # Arguments provided for inheritance
    def error_received(
        self, err: Exception, data: bytes, fds: FileDescriptorArray | None
    ) -> None:
        """Handle an incoming protocol violation such as wrongly encoded JSON.
        The default handler does nothing.
        """

    def send_message(
        self,
        obj: JSONObject,
        fds: list[int] | None = None,
        autoclose: bool = True,
    ) -> asyncio.Future[None]:
        """Send a varlink request or response together with associated file
        descriptors. The returned future is done once the message actually has
        been sent or terminally failed sending. In the latter case, the future
        raises an exception. If autoclose is True, the file descriptors are
        closed after transmission. Otherwise, the caller is responsible for
        closing them after completion of the returned future.
        """
        if self._transport is None:
            fut = asyncio.get_running_loop().create_future()
            fut.set_exception(BrokenPipeError())
            return fut
        fut = self._transport.send_message(
            _JSONEncoder.encode(obj).encode("utf8") + b"\0", fds
        )
        if fds and autoclose:

            @fut.add_done_callback
            def close_fds(_: asyncio.Future[None]) -> None:
                for fd in fds:
                    os.close(fd)

        return fut

    def close(self) -> None:
        """Close the connected transport if any."""
        if self._transport is not None:
            try:
                self._transport.close()
            finally:
                self._transport = None
