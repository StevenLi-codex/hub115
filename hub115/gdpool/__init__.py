# -*- coding: utf-8 -*-
"""GD 号池：滚动 24h 用量账本、容量调度、直传共享盘任务与 London Worker 协议。"""

from .ledger import DEFAULT_DAILY_CAP_BYTES, GIB, WINDOW_SECONDS
from .service import GdPoolService

__all__ = ["DEFAULT_DAILY_CAP_BYTES", "GIB", "WINDOW_SECONDS", "GdPoolService"]
