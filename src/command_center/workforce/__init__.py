"""Operational AI employees: the client caller and the employee report collector.

    attach_workforce(cc, cfg, providers, env, db=None, org_uuid=None) -> WorkforceService

Sets `cc.workforce` for one organization. Storage is PostgreSQL when `db` is given, else in memory.
Gemini (the `fast` model profile) reads calls and reports; without a key, keyword rules are used.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

log = logging.getLogger("command_center.workforce")


def attach_workforce(cc: Any, cfg: Any, providers: Any, env: Mapping[str, str], *, db: Any = None,
                     org_uuid: str | None = None, config_dir: Any = None, channels: Any = None) -> Any:
    from ..errors import ConfigurationError
    from .ai import ModelHandle
    from .base import Context
    from .channels import channels_from_env
    from .service import WorkforceService
    from .settings import load_settings
    from .store import WorkforceStore

    org = cc.policy.organization_id
    store = WorkforceStore.postgres(db, org_uuid, org) if db is not None else WorkforceStore.in_memory()
    model = None
    try:
        profile = cfg.models.profile("fast") if "fast" in cfg.models.profiles else cfg.models.profile(
            cfg.models.default_profile)
        if profile.provider != "mock":
            model = ModelHandle(providers.get(profile.provider), profile.model, min(profile.max_tokens, 4000),
                                profile.effort)
    except ConfigurationError:
        log.warning("no model provider for the workforce agents; keyword rules will be used")
    ctx = Context(org, store, load_settings(config_dir, env), channels or channels_from_env(env), audit=cc.audit,
                  alerts=cc.alerts, idempotency=cc.idempotency, model=model, clock=cc.clock)
    cc.workforce = WorkforceService(ctx)
    return cc.workforce
