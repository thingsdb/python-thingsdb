from __future__ import annotations
import asyncio
import random
import ssl
import time
from pathlib import Path
from collections import defaultdict
from ssl import SSLContext, PROTOCOL_TLS
from typing import Any, TYPE_CHECKING
from concurrent.futures import CancelledError
from .buildin import Buildin
from .protocol import Proto, Protocol, ProtocolWS
from .types import UserInfoType
from ..exceptions import NodeError, AuthError
from ..util import strip_code
from .sessions import save_sessions, load_or_init_sessions
from ..logger import logger
if TYPE_CHECKING:
    from ..room.roombase import RoomBase
    from ..client.package import Package


class Client(Buildin):

    MAX_RECONNECT_WAIT_TIME = 60
    MAX_RECONNECT_TIMEOUT = 10

    def __init__(
            self,
            auto_reconnect: bool = True,
            ssl: bool | ssl.SSLContext | None = None,
            loop: asyncio.AbstractEventLoop | None = None,
            sessions_fn: str | None = None,
    ) -> None:
        """Initialize a ThingsDB client.

        Args:
            auto_reconnect (bool, optional):
                When set to `True`, the client will automatically
                reconnect when a connection is lost. If set to `False` and the
                connection gets lost, one may call the `reconnect()` method to
                make a new connection. The auto-reconnect option will listen to
                node changes and automatically start a reconnect loop if the
                *shutting-down* status is received from the node.
            ssl (SSLContext or bool, optional):
                Accepts an ssl.SSLContext for creating a secure connection
                using SSL/TLS. This argument may simply be set to `True` in
                which case a context using `ssl.PROTOCOL_TLS` is created.
                Defaults to None.
            loop (AbstractEventLoop, optional):
                Can be used to run the client on a specific event loop.
                If this argument is not used, the default event loop will be
                used. Defaults to `None`.
            sessions_fn (str, optional):
                Path to the session store file. Iif omitted, sessions are kept
                in memory only.
        """

        self._loop = loop
        self._auth = None
        self._pool = None
        self._protocol = None
        self._write_pkg = self._ensure_write if auto_reconnect else self._write
        self._reconnect = auto_reconnect
        self._scope = '@t'  # default to thingsdb scope
        self._pool_idx = 0
        self._reconnecting = False
        self._rooms: dict[str, dict[int, RoomBase]] = defaultdict(dict)
        self._rooms_lock = asyncio.Lock()

        if sessions_fn:
            self._sessions_fn = Path(sessions_fn)
            self._sessions = load_or_init_sessions(self._sessions_fn)
        else:
            self._sessions_fn: Path | None = None
            self._sessions: dict[str, bytes] = {}

        if ssl is True:
            self._ssl = SSLContext(PROTOCOL_TLS)
        elif ssl is False:
            self._ssl = None
        else:
            self._ssl = ssl

    def get_rooms(self) -> tuple[RoomBase, ...]:
        """Can be used to get the rooms which are joined.

        Returns:
            a tuple with unique Room instances.
        """
        total: list[RoomBase] = []
        for rooms in self._rooms.values():
            total.extend(rooms.values())
        return tuple(total)

    def get_event_loop(self) -> asyncio.AbstractEventLoop:
        """Can be used to get the event loop.

        Returns:
            AbstractEventLoop: The event loop used by the client.
        """
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return self._loop

    def is_connected(self) -> bool:
        """Can be used to check if the client is connected.

        Returns:
            bool: `True` when the client is connected else `False`.
        """
        return bool(self._protocol and self._protocol.is_connected())

    def set_default_scope(self, scope: str) -> None:
        """Set the default scope.

        Can be used to change the default scope which is initially set to `@t`.

        Args:
            scope (str):
                Set the default scope. A scope may start with either the `/`
                character, or `@`. Examples: "//stuff", "@:stuff", "/node"
        """
        assert scope.startswith('@') or scope.startswith('/')
        self._scope = scope

    def get_default_scope(self) -> str:
        """Get the default scope.

        The default scope may be changed with the `set_default_scope()` method.

        Returns:
            str:
                The default scope which is used by the client when no specific
                scope is specified.
        """
        return self._scope

    def close(self) -> None:
        """Close the ThingsDB connection.

        This method will return immediately so the connection may not be
        closed yet after a call to `close()`. Use the `wait_closed()` method
        after calling this method if this is required.
        """
        self._reconnect = False
        if self._protocol:
            self._protocol.close()

    def connection_info(self) -> str:
        """Returns the current connection info as a string.

        Even with a connection pool, the client has still one active node
        connection at the time, and info for this active connection will be
        returned.

        example: "node0.local:9200"
        """
        if not self.is_connected():
            return 'disconnected'
        socket = self._protocol.info()  # type: ignore
        if socket is None:
            return 'unknown_addr'
        addr, port = socket.getpeername()[:2]
        return f'{addr}:{port}'

    def connect_pool(
            self,
            pool: list[str | tuple[str, int]],
            *auth: str | tuple[str, str]
    ) -> asyncio.Future[None]:
        """Connect using a connection pool.

        When using a connection pool, the client will randomly choose a node
        to connect to. When a node is going down, it will inform the client
        so it will automatically re-connect to another node. Connections will
        automatically authenticate so the connection pool requires credentials
        to perform the authentication.

        Examples:
            >>> await connect_pool([
                'node01.local',             # address as string
                'node02.local',             # port will default to 9200
                ('node03.local', 9201),     # ..or with an explicit port
            ], "admin", "pass")

        Args:
            pool (list of addresses):
                Should be an iterable with node address strings, or tuples
                with `address` and `port` combinations in a tuple or list.
            *auth (str or (str, str)):
                Argument `auth` can be be either a string with a token or a
                tuple with username and password. (the latter may be provided
                as two separate arguments

        Returns:
            asyncio.Future (None):
                Future which should be awaited. The result of the future will
                be set to `None` when successful.

        Remarks:
            Do not use this method if the client is already
            connected. This can be checked with `client.is_connected()`.
        """
        assert self.is_connected() is False
        assert self._reconnecting is False
        assert len(pool), 'pool must contain at least one node'
        if len(auth) == 1:
            _auth = auth[0]  # token or tuple[str, str]
        elif len(auth) == 2 and \
                isinstance(auth[0], str) and \
                isinstance(auth[1], str):
            _auth = (auth[0], auth[1])  # username/password
        else:
            raise TypeError('wrong or missing authentication arguments')

        self._pool = tuple((
            (address, 9200) if isinstance(address, str) else address
            for address in pool))
        self._auth = self._auth_check(_auth)
        self._pool_idx = random.randint(0, len(pool) - 1)
        fut = self.reconnect()
        if fut is None:
            raise ConnectionError('client already connecting')
        return fut

    async def connect(
            self,
            host: str,
            port: int = 9200,
            timeout: int | None = 10):
        """Connect to ThingsDB.

        This method will *only* create a connection, so the connection is not
        authenticated yet. Use the `authenticate(..)` method after creating a
        connection before using the connection.

        Args:
            host (str):
                A hostname, IP address, FQDN or URI (for WebSockets) to connect
                to.
            port (int, optional):
                Integer value between 0 and 65535 and should be the port number
                where a ThingsDB node is listening to for client connections.
                Defaults to 9200. For WebSocket connections the port must be
                provided with the URI (see host argument).
            timeout (int, optional):
                Can be be used to control the maximum time the client will
                attempt to create a connection. The timeout may be set to
                `None` in which case the client will wait forever on a
                response. Defaults to 10.

        Returns:
            asyncio.Future (None):
                Future which should be awaited. The result of the future will
                be set to `None` when successful.

        Remarks:
            Do not use this method if the client is already
            connected. This can be checked with `client.is_connected()`.
        """
        assert self.is_connected() is False
        self._pool = ((host, port),)
        self._pool_idx = 0
        await self._connect(timeout=timeout)

    def reconnect(self) -> asyncio.Future[Any] | None:
        """Re-connect to ThingsDB.

        This method can be used, even when a connection still exists. In case
        of a connection pool, a call to `reconnect()` will switch to another
        node. If the client is already re-connecting, this method returns None,
        otherwise, the reconnect Future is returned, await of the Future is
        possible but not required.
        """
        if self._reconnecting:
            return
        self._reconnecting = True
        return asyncio.ensure_future(self._reconnect_loop(),
                                     loop=self.get_event_loop())

    async def wait_closed(self) -> None:
        """Wait for a connection to close.

        Can be used after calling the `close()` method to determine when the
        connection is actually closed.
        """
        if self._protocol and self._protocol.is_closing():
            await self._protocol.wait_closed()

    async def close_and_wait(self) -> None:
        """Close and wait for the connection to be closed.

        This is equivalent to calling close() and await wait_closed()
        """
        if self._protocol:
            await self._protocol.close_and_wait()

    def is_websocket(self) -> bool:
        return self._protocol.__class__ is ProtocolWS

    async def authenticate(
            self,
            *auth: str | tuple[str, str],
            timeout: int | None = 10
    ) -> None:
        """Authenticate a ThingsDB connection.

        Args:
            *auth (str or (str, str)):
                Argument `auth` can be be either a string with a token or a
                tuple with username and password. (the latter may be provided
                as two separate arguments
            timeout (int, optional):
                Can be be used to control the maximum time in seconds for the
                client to wait for response on the authentication request.
                The timeout may be set to `None` in which case the client will
                wait forever on a response. Defaults to 10.
        """
        if len(auth) == 1:
            _auth = auth[0]  # token or tuple[str, str]
        elif len(auth) == 2 and \
                isinstance(auth[0], str) and \
                isinstance(auth[1], str):
            _auth = (auth[0], auth[1])  # username/password
        else:
            raise TypeError('wrong or missing authentication arguments')

        self._auth = self._auth_check(_auth)
        await self._authenticate(timeout)

    def sessions(self) -> dict[str, bytes]:
        return {k: v for k, v in self._sessions.items()}

    async def clear_session(self, scope: str | None) -> None:
        scope = scope or self._scope
        if scope not in self._sessions:
            return
        try:
            self._sessions.pop(scope)
        except KeyError:
            pass
        else:
            try:
                await self._write_pkg(
                    Proto.REQ_SESSION,
                    [scope, None],
                    timeout=5)
            except Exception:
                pass
            if self._sessions_fn:
                save_sessions(self._sessions, self._sessions_fn)

    def query(
            self,
            code: str,
            scope: str | None = None,
            timeout: int | None = None,
            skip_strip_code: bool = False,
            **kwargs: Any
    ) -> asyncio.Future[Any]:
        """Query ThingsDB.

        Use this method to run `code` in a scope.

        Args:
            code (str):
                ThingsDB code to run.
            scope (str, optional):
                Run the code in this scope. If not specified, the default scope
                will be used. See https://docs.thingsdb.net/v0/overview/scopes/
                for how to format a scope.
            timeout (int, optional):
                Raise a time-out exception if no response is received within X
                seconds. If no time-out is given, the client will wait forever.
                Defaults to `None`.
            skip_strip_code (bool, optional):
                This can be set to True which can be helpful when line numbers
                in syntax errors need to match. When False, the code will be
                stripped from white-space and comments to reduce the code size.
            **kwargs (any, optional):
                Can be used to inject variable into the ThingsDB code.

        Examples:
            Although we could just as easy have wrote everything in the
            ThingsDB code itself, this example shows how to use **kwargs for
            injecting variable into code. In this case the variable `book`.

            >>> res = await client.query(".my_book = book;", book={
                'title': 'Manual ThingsDB'
            })

        Returns:
            asyncio.Future (any):
                Future which should be awaited. The result of the future will
                contain the result of the ThingsDB code when successful.

        Remarks:
            If the ThingsDB code will return with an exception, then this
            exception will be translated to a Python Exception which will be
            raised. See thingsdb.exceptions for all possible exceptions and
            https://docs.thingsdb.net/v0/errors/ for info on the error codes.
        """
        if scope is None:
            scope = self._scope

        if skip_strip_code is False:
            code = strip_code(code)

        data = [scope, code]
        if kwargs:
            data.append(kwargs)  # type: ignore

        return self._write_pkg(
            Proto.REQ_QUERY, data, timeout=timeout)  # type: ignore

    async def _ensure_write(
            self,
            tp: Proto,
            data: Any = None,
            is_bin: bool = False,
            timeout: int | None = None
    ) -> asyncio.Future[Any]:
        if not self._pool:
            raise ConnectionError('no connection')

        start = time.time()

        while True:
            if not self.is_connected():
                logger.info('Wait for a connection')
                self.reconnect()  # ensure the re-connect loop
                await asyncio.sleep(1.0)
                continue

            try:
                assert self._protocol  # we're connected
                res = await self._protocol.write(tp, data, is_bin, timeout)
            except (asyncio.CancelledError,
                    CancelledError, NodeError, AuthError) as e:
                if timeout and time.time() - start > timeout:
                    msg = str(e) or type(e).__name__
                    raise asyncio.TimeoutError(
                        f'failed to transmit within timeout (error: {msg})')

                logger.error(
                    f'Failed to transmit package: '
                    f'{e}({e.__class__.__name__}) (will try again)')
                await asyncio.sleep(1.0)
                continue

            return res

    async def _write(
            self,
            tp: Proto,
            data: Any = None,
            is_bin: bool = False,
            timeout: int | None = None
    ) -> asyncio.Future[Any]:
        if not self.is_connected():
            raise ConnectionError('no connection')
        assert self._protocol  # we are connected
        return await self._protocol.write(tp, data, is_bin, timeout)

    def run(
            self,
            procedure: str,
            *args: Any,
            scope: str | None = None,
            timeout: int | None = None,
            **kwargs: Any,
    ) -> asyncio.Future[Any]:
        """Run a procedure.

        Use this method to run a stored procedure in a scope.

        Args:
            procedure (str):
                Name of the procedure to run.
            *args (any):
                Arguments which are injected as the procedure arguments.
                Instead of positional, the arguments may also be parsed using
                keyword arguments but not both at the same time.
            scope (str, optional):
                Run the procedure in this scope. If not specified, the default
                scope will be used.
                See https://docs.thingsdb.net/v0/overview/scopes/ for how to
                format a scope.
            timeout (int, optional):
                Raise a time-out exception if no response is received within X
                seconds. If no time-out is given, the client will wait forever.
                Defaults to `None`.
            **kwargs (any):
                Arguments which are injected as the procedure arguments.
                Instead of by name, the arguments may also be parsed using
                positional arguments but not both at the same time.

        Returns:
            asyncio.Future (any):
                Future which should be awaited. The result of the future will
                contain the result of the ThingsDB procedure when successful.

        Remarks:
            If the ThingsDB code will return with an exception, then this
            exception will be translated to a Python Exception which will be
            raised. See thingsdb.exceptions for all possible exceptions and
            https://docs.thingsdb.net/v0/errors/ for info on the error codes.
        """
        if scope is None:
            scope = self._scope

        data = [scope, procedure]

        if args:
            data.append(args)  # type: ignore
            if kwargs:
                raise ValueError(
                    'it is not possible to use both keyword arguments '
                    'and positional arguments at the same time')
        elif kwargs:
            data.append(kwargs)  # type: ignore

        return self._write_pkg(
            Proto.REQ_RUN, data, timeout=timeout)  # type: ignore

    def get_user_info(self) -> asyncio.Future[UserInfoType]:
        """Get user info.

        Requires ThingsDB v1.14.0 or higher.
        """
        return self._write_pkg(
            Proto.REQ_USER_INFO, None, timeout=10)  # type: ignore

    async def _emit(
            self,
            room_id: int | str,
            event: str,
            *args: Any,
            scope: str | None = None,
            peers_only: bool = False):
        """Emit an event.

        Use Room(room_id, scope=scope).emit(..) instead of this function to
        emit an event to a roomId.

        Args:
            room_id (int/str):
                Room Id to emit the event to.
            event (str):
                Name of the event to emit.
            *args:
                Additional argument to send with the event.
            scope (str, optional):
                Find the room in this scope. If not specified, the
                default scope will be used. Only collection scopes may contain
                rooms so only collection scopes can be used.
                See https://docs.thingsdb.net/v0/overview/scopes/ for how to
                format a scope.

        Returns:
            asyncio.Future (None):
                Future which should be awaited. The result of the future will
                be set to `None` when successful.
        """
        if scope is None:
            scope = self._scope
        proto = Proto.REQ_EMIT_PEER if peers_only else Proto.REQ_EMIT
        await self._write_pkg(proto, [scope, room_id, event, *args])

    def _join(self, *ids: int | str,
              scope: str | None = None
              ) -> asyncio.Future[list[int | None]]:
        """Join one or more rooms.

        Args:
            *ids (int/str):
                Room Ids to join. No error is returned in case one of
                the given room Ids are not found within the collection.
                Instead, the return value will contain `None` instead of the
                Id in the returned list.
            scope (str, optional):
                Join room(s) in this scope. If not specified, the
                default scope will be used. Only collection scopes may contain
                rooms so only collection scopes can be used.
                See https://docs.thingsdb.net/v0/overview/scopes/ for how to
                format a scope.

        Returns:
            asyncio.Future ([*ids]):
                Returns a Future which result will be set to a `list` with all
                the room Ids from the request. If, and only if a given room Id
                was not found in the collection, then the room Id at this
                position in the list will be `None`.
        """
        if scope is None:
            scope = self._scope

        return self._write_pkg(Proto.REQ_JOIN, [scope, *ids])  # type: ignore

    def _leave(self, *ids: int | str,
               scope: str | None = None
               ) -> asyncio.Future[list[int | None]]:
        """Leave one or more rooms.

        Stop receiving events for the rooms given by one or more ids. It is
        possible that the client receives an event shortly after calling the
        unsubscribe method because the event was queued.

        Args:
            *ids (int):
                Thing IDs to unsubscribe. No error is returned in case one of
                the given things are not found within the collection or if the
                thing was not being watched.
            scope (str, optional):
                Unsubscribe for things in this scope. If not specified, the
                default scope will be used. Only collection scopes may contain
                things so only collection scopes can be used.
                See https://docs.thingsdb.net/v0/overview/scopes/ for how to
                format a scope.

        Returns:
            asyncio.Future ([*ids]]):
                Returns a Future which result will be set to a `list` with all
                the room Ids from the request. If, and only if a given room Id
                was not found in the collection, then the room Id at this
                position in the list will be `None`.
        """
        if scope is None:
            scope = self._scope

        return self._write_pkg(Proto.REQ_LEAVE, [scope, *ids])  # type: ignore

    @staticmethod
    def _auth_check(auth: str | tuple[str, str]) -> str | tuple[str, str]:
        assert ((
            isinstance(auth, (list, tuple)) and
            len(auth) == 2 and
            isinstance(auth[0], str) and
            isinstance(auth[1], str)
        ) or (
            isinstance(auth, str)
        )), (
            'expecting the authentication argument to be a "token-string" '
            'or a tuple like ("username", "password").'
        )
        return auth

    @staticmethod
    def _is_websocket_host(host: str) -> bool:
        return host.startswith('ws://') or host.startswith('wss://')

    async def _connect(self, timeout: int | None = 10):
        if not self._pool:
            return
        host, port = self._pool[self._pool_idx]
        try:
            if self._is_websocket_host(host):
                conn = ProtocolWS(
                    on_connection_lost=self._on_connection_lost,
                    on_event=self._on_event,
                    on_session=self._on_session
                ).connect(uri=host, ssl=self._ssl)
                self._protocol = await asyncio.wait_for(
                    conn,
                    timeout=timeout)
            else:
                loop = self.get_event_loop()
                conn = loop.create_connection(
                    lambda: Protocol(
                        on_connection_lost=self._on_connection_lost,
                        on_event=self._on_event,
                        on_session=self._on_session,
                        loop=loop),
                    host=host,
                    port=port,
                    ssl=self._ssl)
                _, self._protocol = await asyncio.wait_for(
                    conn,
                    timeout=timeout)
        finally:
            self._pool_idx += 1
            self._pool_idx %= len(self._pool)

    async def _on_room(self, scope: str | None, room_id: int, pkg: Package):
        async with self._rooms_lock:
            try:
                if scope is None:
                    # Fallback for ThingsDB < 1.8.6
                    for rooms in self._rooms.values():
                        room = rooms.get(room_id)
                        if room is not None:
                            break
                    else:
                        raise KeyError
                else:
                    room = self._rooms[scope][room_id]
            except KeyError:
                logger.warning(
                    f'Got an event (tp:{pkg.tp}) for room Id {room_id} but '
                    f'the room is not known by the ThingsDB client')
            else:
                task = room._on_event(pkg)
                if isinstance(task, asyncio.Task):
                    await task

    def _on_event(self, pkg: Package):
        if pkg.tp == Proto.ON_NODE_STATUS:
            assert pkg.data is not None
            status, node_id = pkg.data['status'], pkg.data['id']

            if self._reconnect and status == 'SHUTTING_DOWN':
                self.reconnect()

            logger.debug(
                f'Node with Id {node_id} has changed its status to: {status}')
            return

        try:
            scope = pkg.data.get('scope')  # ThingsDB < 1.8.6
            room_id: int = pkg.data['id']
        except KeyError:
            if pkg.tp == Proto.ON_WARN:
                warn = pkg.data
                logger.warning(
                    f'ThingsDB: '
                    f'{warn["warn_msg"]} ({warn["warn_code"]})')
            else:
                logger.warning(
                    f'Unexpected event: tp:{pkg.tp} data:{pkg.data}')
        else:
            asyncio.ensure_future(self._on_room(scope, room_id, pkg),
                                  loop=self.get_event_loop())

    def _on_session(self, pkg: Package):
        scope, session = pkg.data
        self._sessions[scope] = session
        if self._sessions_fn:
            save_sessions(self._sessions, self._sessions_fn)

    def _on_connection_lost(self, protocol: asyncio.Protocol, exc: Exception):
        if self._protocol is not protocol:
            return
        self._protocol = None
        if self._reconnect:
            self.reconnect()

    async def _reconnect_loop(self):
        assert self._pool  # only when we have a pool
        try:
            wait_time = 1
            timeout = 2
            protocol = self._protocol
            while True:
                host, port = self._pool[self._pool_idx]
                try:
                    await self._connect(timeout=timeout)
                    await self._ping(timeout=3)
                    await self._authenticate(timeout=10)
                    await asyncio.wait_for(self._rejoin(), timeout=10)
                except Exception as e:
                    name = host if self._is_websocket_host(host) else \
                        f'{host}:{port}'
                    logger.error(
                        f'Connecting to {name} failed: '
                        f'{e}({e.__class__.__name__}), '
                        f'Try next connect in {wait_time} seconds'
                    )
                else:
                    if protocol and protocol.is_connected():
                        # make sure the `old` connection will be dropped
                        self.get_event_loop().call_later(10.0, protocol.close)
                    break

                await asyncio.sleep(wait_time)
                wait_time *= 2
                wait_time = min(wait_time, self.MAX_RECONNECT_WAIT_TIME)
                timeout = min(timeout+1, self.MAX_RECONNECT_TIMEOUT)
        finally:
            self._reconnecting = False

    async def _ping(self, timeout: int | None):
        return await self._write(Proto.REQ_PING, timeout=timeout)

    async def _authenticate(self, timeout: int | None) -> None:
        await self._write(
            Proto.REQ_AUTH,
            data=self._auth,
            timeout=timeout)
        for scope, session in self._sessions.items():
            try:
                await self._write_pkg(
                    Proto.REQ_SESSION,
                    data=[scope, session],
                    timeout=timeout)
            except Exception as e:
                logger.warning(f"failed to set session: {e}")

    async def _rejoin(self):
        if not self._rooms:
            return  # do nothig if no rooms are used

        # re-arrange the rooms per scope to combine joins in a less requests
        scopes: dict[str, list[int]] = defaultdict(list)
        for rooms in self._rooms.values():
            for room in rooms.values():
                if room.id and room.scope:
                    scopes[room.scope].append(room.id)

        # join request per scope, each for one or more rooms
        await asyncio.gather(*[
            self._join(*ids, scope=scope)
            for scope, ids in scopes.items()])
