"""Read-only facade over an openstacksdk connection.

The facade exposes only explicitly allowlisted read methods. There is no
generic passthrough: any other attribute (``delete_server``, ``session``,
``put``, ...) raises :class:`ReadOnlyViolation`. The real connection is created
lazily by an injectable factory, so tests use fixture-backed fakes and never
touch the network or ``clouds.yaml``.
"""

import contextlib
import itertools
import warnings
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    NoReturn,
    Optional,
    Tuple,
)

import requests
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc

from ostack_agent.config import Config
from ostack_agent.readonly import (
    ReadOnlyViolation,
    check_http_request,
    identity_token_target,
)
from ostack_agent.redact import redact_text

__all__ = [
    "ApiError",
    "CloudNotConfigured",
    "FORBIDDEN_MESSAGE",
    "Forbidden",
    "NotFound",
    "ReadOnlyBlockStorage",
    "ReadOnlyCloud",
    "ReadOnlyCompute",
    "ReadOnlyIdentity",
    "ReadOnlyImage",
    "ReadOnlyNetwork",
    "ReadOnlyViolation",
    "HTTP_GUARD_NOT_INSTALLED",
    "default_connection_factory",
    "pinned_connection_factory",
    "http_guard_installed",
    "install_http_guard",
    "require_cloud",
    "to_dict",
]

ConnectionFactory = Callable[[], Any]

_MAX_ERROR_LEN = 200

# Fixed text for an HTTP 403: the exception detail (policy rule names, request
# IDs, tokens) is never shown, and the text does not suggest widening the
# credential or the policy. It names no role: a 403 is final for whatever role
# the current credential holds (same text as ``osc.FORBIDDEN_MESSAGE``).
FORBIDDEN_MESSAGE = "403: policy denies this for the current credential (final, not retried)"


class ApiError(Exception):
    """An OpenStack API call failed. The message is short and redacted."""


class NotFound(ApiError):
    """The requested resource does not exist (or is not visible)."""


class Forbidden(ApiError):
    """The API refused the call (HTTP 403); ``str()`` is :data:`FORBIDDEN_MESSAGE`."""

    def __init__(self) -> None:
        super().__init__(FORBIDDEN_MESSAGE)


class CloudNotConfigured(ApiError):
    """``cloud`` is not set in config.yaml."""


def _deny(owner: str, name: str) -> NoReturn:
    # Dunder lookups (copy, pickle, hasattr probes) stay plain AttributeErrors.
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(name)
    raise ReadOnlyViolation(f"{owner}: attribute not on the read-only allowlist")


def _is_forbidden(exc: Exception) -> bool:
    if isinstance(exc, (sdk_exc.ForbiddenException, ksa_exc.Forbidden)):
        return True
    for attr in ("status_code", "http_status"):
        status = getattr(exc, attr, None)
        if isinstance(status, int) and not isinstance(status, bool) and status == 403:
            return True
    return False


def _api_error(exc: Exception) -> ApiError:
    if _is_forbidden(exc):
        return Forbidden()
    detail = " ".join(str(exc).split())
    detail = redact_text(detail)[:_MAX_ERROR_LEN]
    message = type(exc).__name__ + (f": {detail}" if detail else "")
    return ApiError(message)


@contextlib.contextmanager
def _quiet_sdk() -> Iterator[None]:
    """Silence SDK deprecation warnings (``RemovedFieldWarning`` is emitted for
    every deprecated hypervisor field it builds or serializes) so stderr stays
    one short line."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        yield


def to_dict(resource: Any) -> Dict[str, Any]:
    """Convert an SDK resource (or a plain mapping) to a dict."""
    if isinstance(resource, dict):
        return dict(resource)
    to_dict_method = getattr(resource, "to_dict", None)
    if callable(to_dict_method):
        with _quiet_sdk():
            return dict(to_dict_method())
    raise ApiError("unexpected API result type")


def _bounded_dicts(items: Iterable[Any], max_items: Optional[int]) -> List[Dict[str, Any]]:
    """Convert at most ``max_items`` items of an SDK list generator to dicts.

    The generator is only advanced ``max_items`` times (``itertools.islice``),
    so a large list is never pulled completely; ``None`` reads everything.
    """
    if max_items is not None:
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1:
            raise ValueError("max_items must be a positive integer")
        items = itertools.islice(items, max_items)
    return [to_dict(item) for item in items]


class ReadOnlyCompute:
    """Allowlisted read methods of the compute proxy."""

    __slots__ = ("_proxy",)

    def __init__(self, proxy: Any) -> None:
        object.__setattr__(self, "_proxy", proxy)

    def __getattr__(self, name: str) -> NoReturn:
        _deny("compute", name)

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise ReadOnlyViolation("compute: facade is immutable")

    def servers(
        self, *, all_projects: bool = False, max_items: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """List servers with details: the current project, or every project
        with ``all_projects`` (needs a policy that allows it). At most
        ``max_items`` records are read from the SDK generator."""
        try:
            if all_projects:
                items = self._proxy.servers(details=True, all_projects=True)
            else:
                items = self._proxy.servers(details=True)
            return _bounded_dicts(items, max_items)
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_server(self, server_id: str) -> Dict[str, Any]:
        """Show one server by ID; raises :class:`NotFound` if missing."""
        try:
            return to_dict(self._proxy.get_server(server_id))
        except sdk_exc.NotFoundException:
            raise NotFound("server not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def find_server(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Find a server by name or ID; ``None`` if missing."""
        try:
            found = self._proxy.find_server(name_or_id, ignore_missing=True)
        except sdk_exc.NotFoundException:
            return None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return None if found is None else to_dict(found)

    def server_actions(self, server_id: str) -> List[Dict[str, Any]]:
        """List instance actions of one server; raises :class:`NotFound`."""
        try:
            return [to_dict(item) for item in self._proxy.server_actions(server_id)]
        except sdk_exc.NotFoundException:
            raise NotFound("server not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def hypervisors(self) -> List[Dict[str, Any]]:
        """List hypervisors with details."""
        try:
            with _quiet_sdk():
                return [to_dict(item) for item in self._proxy.hypervisors(details=True)]
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_hypervisor(self, hypervisor_id: str) -> Dict[str, Any]:
        """Show one hypervisor by ID; raises :class:`NotFound` if missing."""
        try:
            with _quiet_sdk():
                return to_dict(self._proxy.get_hypervisor(hypervisor_id))
        except sdk_exc.NotFoundException:
            raise NotFound("hypervisor not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def find_hypervisor(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Find a hypervisor by hostname or ID; ``None`` if missing."""
        try:
            with _quiet_sdk():
                found = self._proxy.find_hypervisor(name_or_id, ignore_missing=True)
        except sdk_exc.NotFoundException:
            return None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return None if found is None else to_dict(found)

    def flavors(self) -> List[Dict[str, Any]]:
        """List flavors with details; extra specs are never fetched per flavor."""
        try:
            return [
                to_dict(item) for item in self._proxy.flavors(details=True, get_extra_specs=False)
            ]
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_flavor(self, flavor_id: str) -> Dict[str, Any]:
        """Show one flavor by ID; raises :class:`NotFound` if missing.

        ``extra_specs`` is only filled when the API returns it inline
        (microversion >= 2.61); see :meth:`get_flavor_extra_specs`.
        """
        try:
            return to_dict(self._proxy.get_flavor(flavor_id, get_extra_specs=False))
        except sdk_exc.NotFoundException:
            raise NotFound("flavor not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def find_flavor(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Find a flavor by name or ID; ``None`` if missing."""
        try:
            found = self._proxy.find_flavor(name_or_id, ignore_missing=True, get_extra_specs=False)
        except sdk_exc.NotFoundException:
            return None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return None if found is None else to_dict(found)

    def get_flavor_extra_specs(self, flavor_id: str) -> Dict[str, Any]:
        """Extra specs of one flavor (``GET /flavors/{id}/os-extra_specs``)."""
        try:
            result = to_dict(self._proxy.fetch_flavor_extra_specs(flavor_id))
        except sdk_exc.NotFoundException:
            raise NotFound("flavor not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        specs = result.get("extra_specs")
        return dict(specs) if isinstance(specs, dict) else {}

    def services(self) -> List[Dict[str, Any]]:
        """List compute services."""
        try:
            return [to_dict(item) for item in self._proxy.services()]
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_quota_set(self, project_id: str) -> Dict[str, Any]:
        """Compute quota of one project, with usage; raises :class:`NotFound`."""
        try:
            return to_dict(self._proxy.get_quota_set(project_id, usage=True))
        except sdk_exc.NotFoundException:
            raise NotFound("compute quota not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None


class ReadOnlyNetwork:
    """Allowlisted read methods of the network proxy."""

    __slots__ = ("_proxy",)

    def __init__(self, proxy: Any) -> None:
        object.__setattr__(self, "_proxy", proxy)

    def __getattr__(self, name: str) -> NoReturn:
        _deny("network", name)

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise ReadOnlyViolation("network: facade is immutable")

    def agents(self) -> List[Dict[str, Any]]:
        """List network agents."""
        try:
            return [to_dict(item) for item in self._proxy.agents()]
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_agent(self, agent_id: str) -> Dict[str, Any]:
        """Show one network agent by ID; raises :class:`NotFound` if missing."""
        try:
            return to_dict(self._proxy.get_agent(agent_id))
        except sdk_exc.NotFoundException:
            raise NotFound("agent not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def ports(
        self, *, project_id: Optional[str] = None, max_items: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """List ports: only those of ``project_id`` when given (a filter on
        the request), else every port the credential may see. At most
        ``max_items`` records are read from the SDK generator."""
        try:
            if project_id is not None:
                items = self._proxy.ports(project_id=project_id)
            else:
                items = self._proxy.ports()
            return _bounded_dicts(items, max_items)
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_port(self, port_id: str) -> Dict[str, Any]:
        """Show one port by ID; raises :class:`NotFound` if missing."""
        try:
            return to_dict(self._proxy.get_port(port_id))
        except sdk_exc.NotFoundException:
            raise NotFound("port not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def find_port(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Find a port by name or ID; ``None`` if missing."""
        try:
            found = self._proxy.find_port(name_or_id, ignore_missing=True)
        except sdk_exc.NotFoundException:
            return None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return None if found is None else to_dict(found)

    def get_quota(self, project_id: str) -> Dict[str, Any]:
        """Network quota of one project, with usage; raises :class:`NotFound`."""
        try:
            return to_dict(self._proxy.get_quota(project_id, details=True))
        except sdk_exc.NotFoundException:
            raise NotFound("network quota not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None


class ReadOnlyBlockStorage:
    """Allowlisted read methods of the block storage (Cinder) proxy."""

    __slots__ = ("_proxy",)

    def __init__(self, proxy: Any) -> None:
        object.__setattr__(self, "_proxy", proxy)

    def __getattr__(self, name: str) -> NoReturn:
        _deny("block_storage", name)

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise ReadOnlyViolation("block_storage: facade is immutable")

    def volumes(
        self, *, all_projects: bool = False, max_items: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """List volumes with details: the current project, or every project
        with ``all_projects`` (needs a policy that allows it). At most
        ``max_items`` records are read from the SDK generator."""
        try:
            if all_projects:
                items = self._proxy.volumes(details=True, all_projects=True)
            else:
                items = self._proxy.volumes(details=True)
            return _bounded_dicts(items, max_items)
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_volume(self, volume_id: str) -> Dict[str, Any]:
        """Show one volume by ID; raises :class:`NotFound` if missing."""
        try:
            return to_dict(self._proxy.get_volume(volume_id))
        except sdk_exc.NotFoundException:
            raise NotFound("volume not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def find_volume(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Find a volume by name or ID; ``None`` if missing."""
        try:
            found = self._proxy.find_volume(name_or_id, ignore_missing=True)
        except sdk_exc.NotFoundException:
            return None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return None if found is None else to_dict(found)

    def get_quota_set(self, project_id: str) -> Dict[str, Any]:
        """Block storage quota of one project, with usage; raises :class:`NotFound`."""
        try:
            return to_dict(self._proxy.get_quota_set(project_id, usage=True))
        except sdk_exc.NotFoundException:
            raise NotFound("volume quota not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None


class ReadOnlyImage:
    """Allowlisted read method of the image (Glance) proxy: one image by ID."""

    __slots__ = ("_proxy",)

    def __init__(self, proxy: Any) -> None:
        object.__setattr__(self, "_proxy", proxy)

    def __getattr__(self, name: str) -> NoReturn:
        _deny("image", name)

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise ReadOnlyViolation("image: facade is immutable")

    def get_image(self, image_id: str) -> Dict[str, Any]:
        """Show one image by ID (``GET /v2/images/{id}``); raises :class:`NotFound`."""
        try:
            return to_dict(self._proxy.get_image(image_id))
        except sdk_exc.NotFoundException:
            raise NotFound("image not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None


class ReadOnlyIdentity:
    """Allowlisted read methods of the identity (Keystone) proxy: one project
    by ID and one application credential of a user by ID."""

    __slots__ = ("_proxy",)

    def __init__(self, proxy: Any) -> None:
        object.__setattr__(self, "_proxy", proxy)

    def __getattr__(self, name: str) -> NoReturn:
        _deny("identity", name)

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise ReadOnlyViolation("identity: facade is immutable")

    def get_project(self, project_id: str) -> Dict[str, Any]:
        """Show one project by ID (``GET /v3/projects/{id}``); raises :class:`NotFound`."""
        try:
            return to_dict(self._proxy.get_project(project_id))
        except sdk_exc.NotFoundException:
            raise NotFound("project not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None

    def get_application_credential(self, user_id: str, credential_id: str) -> Dict[str, Any]:
        """Show one application credential
        (``GET /v3/users/{user_id}/application_credentials/{id}``);
        raises :class:`NotFound`."""
        try:
            return to_dict(self._proxy.get_application_credential(user_id, credential_id))
        except sdk_exc.NotFoundException:
            raise NotFound("application credential not found") from None
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None


def _id_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _application_credential_id(access: Any) -> Any:
    """Application credential ID of a keystoneauth ``AccessInfoV3``.

    Newer keystoneauth has ``application_credential_id``; older releases only
    keep the raw token body (``_data["token"]["application_credential"]``).
    """
    try:
        found = getattr(access, "application_credential_id", None)
    except (KeyError, TypeError):
        found = None
    if found is not None:
        return found
    data = getattr(access, "_data", None)
    token = data.get("token") if isinstance(data, Mapping) else None
    credential = token.get("application_credential") if isinstance(token, Mapping) else None
    return credential.get("id") if isinstance(credential, Mapping) else None


def _token_role_names(access: Any) -> Any:
    """Role names of a keystoneauth ``AccessInfoV3`` (implied roles included).

    ``role_names`` is read first; older keystoneauth releases (or a property
    failing on an odd token body) fall back to the raw token body
    (``_data["token"]["roles"][*]["name"]``).
    """
    try:
        found = getattr(access, "role_names", None)
    except (KeyError, TypeError, AttributeError):
        found = None
    if isinstance(found, (list, tuple)):
        return found
    data = getattr(access, "_data", None)
    token = data.get("token") if isinstance(data, Mapping) else None
    roles = token.get("roles") if isinstance(token, Mapping) else None
    if not isinstance(roles, (list, tuple)):
        return ()
    return [role.get("name") for role in roles if isinstance(role, Mapping)]


class ReadOnlyCloud:
    """Read-only entry point exposing the ``compute``, ``network``,
    ``block_storage``, ``image`` and ``identity`` facades.

    One connection is opened lazily on first use and shared by all facades.
    The factory and the connection live in name-mangled slots, so the usual
    names (``_conn``, ``connection``, ``session``, ...) hit the deny path;
    only ID and role name strings (:meth:`current_project_id`,
    :meth:`current_application_credential`, :meth:`current_role_names`) leave
    the facade.
    """

    __slots__ = (
        "__factory",
        "__conn",
        "_compute",
        "_network",
        "_block_storage",
        "_image",
        "_identity",
    )

    def __init__(self, connection_factory: ConnectionFactory) -> None:
        object.__setattr__(self, "_ReadOnlyCloud__factory", connection_factory)
        object.__setattr__(self, "_ReadOnlyCloud__conn", None)
        object.__setattr__(self, "_compute", None)
        object.__setattr__(self, "_network", None)
        object.__setattr__(self, "_block_storage", None)
        object.__setattr__(self, "_image", None)
        object.__setattr__(self, "_identity", None)

    def __getattr__(self, name: str) -> NoReturn:
        _deny("cloud", name)

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise ReadOnlyViolation("cloud: facade is immutable")

    def __connect(self) -> Any:
        if self.__conn is None:
            try:
                connection = self.__factory()
            except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
                raise _api_error(exc) from None
            object.__setattr__(self, "_ReadOnlyCloud__conn", connection)
        return self.__conn

    def current_project_id(self) -> Optional[str]:
        """ID of the project the connection is scoped to (``None`` if unknown).

        Only the ID string is returned; the connection itself is never exposed.
        """
        try:
            project_id = self.__connect().current_project_id
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        if project_id is None:
            return None
        text = str(project_id).strip()
        return text or None

    def current_application_credential(self) -> Tuple[Optional[str], Optional[str]]:
        """``(user_id, application_credential_id)`` from the connection's token.

        The application credential ID is ``None`` when the token was not
        issued for an application credential. Only the two ID strings are
        returned; the connection, session, auth plugin and token never leave
        the facade. No API call is made besides the token request itself.
        """
        try:
            session = self.__connect().session
            auth = getattr(session, "auth", None)
            get_access = getattr(auth, "get_access", None)
            if not callable(get_access):
                return None, None
            access = get_access(session)
            user_id = _id_text(getattr(access, "user_id", None))
            credential_id = _id_text(_application_credential_id(access))
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return user_id, credential_id

    def current_role_names(self) -> Tuple[str, ...]:
        """Sorted, unique role names of the connection's token.

        Keystone puts the implied roles in the token too, so a role that
        implies ``admin`` shows up as ``admin``. Names are stripped; values
        that are not non-empty strings are ignored. An empty tuple means no
        role could be read (no auth plugin, or a token without roles). Only
        the name strings are returned; the connection, session, auth plugin
        and token never leave the facade. No API call is made besides the
        token request itself.
        """
        try:
            session = self.__connect().session
            auth = getattr(session, "auth", None)
            get_access = getattr(auth, "get_access", None)
            if not callable(get_access):
                return ()
            names = _token_role_names(get_access(session))
        except (sdk_exc.SDKException, ksa_exc.ClientException) as exc:
            raise _api_error(exc) from None
        return tuple(sorted({text for text in map(_id_text, names) if text}))

    def close(self) -> None:
        """Close the connection when one was opened; no request is made.

        Nothing is opened when there is no connection yet. The facade is not
        meant to be used afterwards.
        """
        connection = self.__conn
        if connection is None:
            return
        object.__setattr__(self, "_ReadOnlyCloud__conn", None)
        close = getattr(connection, "close", None)
        if callable(close):
            close()

    @property
    def compute(self) -> ReadOnlyCompute:
        if self._compute is None:
            proxy = self.__connect().compute
            object.__setattr__(self, "_compute", ReadOnlyCompute(proxy))
        return self._compute

    @property
    def network(self) -> ReadOnlyNetwork:
        if self._network is None:
            proxy = self.__connect().network
            object.__setattr__(self, "_network", ReadOnlyNetwork(proxy))
        return self._network

    @property
    def block_storage(self) -> ReadOnlyBlockStorage:
        if self._block_storage is None:
            proxy = self.__connect().block_storage
            object.__setattr__(self, "_block_storage", ReadOnlyBlockStorage(proxy))
        return self._block_storage

    @property
    def image(self) -> ReadOnlyImage:
        if self._image is None:
            proxy = self.__connect().image
            object.__setattr__(self, "_image", ReadOnlyImage(proxy))
        return self._image

    @property
    def identity(self) -> ReadOnlyIdentity:
        if self._identity is None:
            proxy = self.__connect().identity
            object.__setattr__(self, "_identity", ReadOnlyIdentity(proxy))
        return self._identity


def require_cloud(cfg: Config) -> str:
    """Return ``cfg.cloud`` or raise :class:`CloudNotConfigured`.

    Checked before any connection so the SDK never silently falls back to
    ``OS_*`` environment defaults.
    """
    if not cfg.cloud:
        raise CloudNotConfigured(
            "cloud is not set in config.yaml (name of a reader cloud in clouds.yaml)"
        )
    return cfg.cloud


# Fixed text when the HTTP guard cannot be put in place: no connection is
# made and no request is sent.
HTTP_GUARD_NOT_INSTALLED = (
    "read-only HTTP guard could not be installed on the API session; no request was sent"
)


# Marker on the guarded ``send`` function: :func:`http_guard_installed`
# only trusts a ``send`` that carries this exact object.
_GUARD_MARK_ATTR = "_ostack_http_guard"
_GUARD_MARK = object()

RefusalCallback = Callable[[ReadOnlyViolation], None]


def install_http_guard(session: Any, on_refused: Optional[RefusalCallback] = None) -> None:
    """Put the read-only HTTP guard on a keystoneauth1 ``Session``.

    The guard wraps ``send`` of the session's ``requests.Session``: every
    request the keystoneauth session makes (SDK proxies, version discovery,
    the token request and re-authentication, retries and redirects) passes
    through it with its final method and URL, and
    :func:`~ostack_agent.readonly.check_http_request` refuses anything but
    GET/HEAD and the POST to ``<auth_url>/v3/auth/tokens`` BEFORE the
    transport adapter is reached. The identity endpoint is taken from the
    session's auth plugin (``auth_url``), the URL keystoneauth posts to.

    ``on_refused`` (optional) is called with the refusal before it is
    raised, so a caller whose library swallows exceptions (python-
    openstackclient) still learns that a request was refused.

    Fail closed: raises :class:`ReadOnlyViolation` (fixed message) when the
    auth plugin has no usable ``auth_url`` or the guard cannot be installed.
    """
    auth = getattr(session, "auth", None)
    token_target = identity_token_target(getattr(auth, "auth_url", None))
    transport = getattr(session, "session", None)
    if not isinstance(transport, requests.Session):
        raise ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED)
    original_send = transport.send

    def guarded_send(request: Any, **kwargs: Any) -> Any:
        try:
            check_http_request(
                getattr(request, "method", None), getattr(request, "url", None), token_target
            )
        except ReadOnlyViolation as exc:
            if on_refused is not None:
                on_refused(exc)
            raise
        return original_send(request, **kwargs)

    setattr(guarded_send, _GUARD_MARK_ATTR, _GUARD_MARK)
    try:
        transport.send = guarded_send  # type: ignore[method-assign]
    except (AttributeError, TypeError):
        raise ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED) from None
    if transport.send is not guarded_send:
        raise ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED)


def http_guard_installed(session: Any) -> bool:
    """True when ``session`` is a keystoneauth1-style session whose
    ``requests.Session`` sends through the guard of :func:`install_http_guard`.

    Only the outermost ``send`` counts: a wrapper put around the guard (or
    a session without a ``requests`` transport) is reported as not guarded.
    """
    transport = getattr(session, "session", None)
    if not isinstance(transport, requests.Session):
        return False
    send = getattr(transport, "send", None)
    return getattr(send, _GUARD_MARK_ATTR, None) is _GUARD_MARK


def _guarded_connection(cloud_region: Any) -> Any:
    """Connection of ``cloud_region`` whose session carries the HTTP guard."""
    import openstack.connection

    session = cloud_region.get_session()
    install_http_guard(session)
    connection = openstack.connection.Connection(config=cloud_region)
    if getattr(connection, "session", None) is not session:
        raise ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED)
    return connection


def default_connection_factory(cfg: Config) -> ConnectionFactory:
    """Return a zero-argument factory opening the real connection lazily.

    The connection is built from the cloud region's keystoneauth session
    after :func:`install_http_guard` put the read-only HTTP guard on it, so
    no request of the connection (not even the first token request) can
    bypass the guard. If the guard cannot be installed, or the connection
    does not use the guarded session, no connection is returned.
    """
    require_cloud(cfg)

    def _connect() -> Any:
        import openstack.config

        cloud_region = openstack.config.get_cloud_region(cloud=cfg.cloud, region_name=cfg.region)
        return _guarded_connection(cloud_region)

    return _connect


def pinned_connection_factory(cfg: Config, config_file: str, secure_file: str) -> ConnectionFactory:
    """Like :func:`default_connection_factory`, but the cloud comes from one file.

    openstacksdk loads ``cfg.cloud`` only from ``config_file`` (merged with
    ``secure_file``), with no vendor profile file and no environment
    variable (``OS_*``, ``OS_CLIENT_CONFIG_FILE``, ``OS_CLOUD``): the cwd,
    ``XDG_CONFIG_HOME`` and the default search path play no part. The
    connection is guarded and fails closed exactly like the default one.
    """
    require_cloud(cfg)

    def _connect() -> Any:
        from openstack.config import loader

        config = loader.OpenStackConfig(
            config_files=[config_file],
            secure_files=[secure_file],
            vendor_files=[],
            load_envvars=False,
        )
        cloud_region = config.get_one(cloud=cfg.cloud, region_name=cfg.region)
        return _guarded_connection(cloud_region)

    return _connect
