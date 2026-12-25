# SPDX-License-Identifier: Apache-2.0
"""将服务管理器交付的离线规则接入 mei 的清单错误接口。"""

from collections.abc import Callable
from functools import cache, wraps

from mei import _service_pin, service_contract
from mei.manifest import ManifestError

LIFECYCLE = service_contract.LIFECYCLE
RESERVED_ARGS = service_contract.RESERVED_ARGS
route_actions = service_contract.route_actions
resolve_entry = service_contract.resolve_entry


@cache
def verify_contract(
    version: int = _service_pin.SCHEMA_VERSION, digest: str = _service_pin.SHA256
) -> None:
    """构建工具须使用同一版服务契约，启动服务不需要安装 mei。"""
    if (
        version != _service_pin.SCHEMA_VERSION
        or version != service_contract.SCHEMA_VERSION
        or digest != _service_pin.SHA256
        or digest != service_contract.contract_digest()
    ):
        raise ManifestError("服务声明规则版本或摘要不一致，请核对工具安装来源")


def _adapt[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    @wraps(fn)
    def checked(*args: P.args, **kwargs: P.kwargs) -> T:
        verify_contract()
        try:
            return fn(*args, **kwargs)
        except service_contract.ServiceError as exc:
            raise ManifestError(str(exc)) from exc

    return checked


load_service = _adapt(service_contract.load_service)
parse_service = _adapt(service_contract.parse_service)
validate_schema = _adapt(service_contract.validate_schema)
check_actions = _adapt(service_contract.check_actions)
check_service_artifacts = _adapt(service_contract.check_service_artifacts)
check_artifact = _adapt(service_contract.check_artifact)
check_specifier = _adapt(service_contract.check_specifier)
