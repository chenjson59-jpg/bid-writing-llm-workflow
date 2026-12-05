"""T-054 真实 caller 模式：模式开关、生产 caller 构造与真实运行目录。

离线（默认）与真实模式共用同一 runner 与指标函数，本模块只负责三件事：

- 解析 CLI/环境变量开关：默认离线，CI 不设置开关即永不触网；
- 复用生产 `DeepSeekModelCaller`：缺密钥显式失败，不回退脚本夹具；
- 分配 `tmp_output/eval-real/` 下的 UTC 时间戳运行目录，同秒碰撞加后缀。

真实模式的产物语义（非门禁冒烟、信息性 diff）由两个 runner 各自编排。
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.config import REPO_ROOT, settings
from src.extraction.extractor import DeepSeekModelCaller

if TYPE_CHECKING:
    from src.extraction.extractor import ModelCaller

MODE_OFFLINE = "offline"
MODE_REAL = "real"
#: 真实模式环境变量开关；CLI --real 优先于该变量
REAL_CALLER_ENV = "EVAL_REAL_CALLER"

REAL_EVAL_DIRNAME = "eval-real"
#: 真实运行根目录（tmp_output 已在 .gitignore）；测试可 monkeypatch 重定向
REAL_EVAL_BASE = REPO_ROOT / "tmp_output" / REAL_EVAL_DIRNAME
EXTRACTION_REPORT_NAME = "extraction_real_report.json"
WRITING_REPORT_NAME = "writing_real_report.json"
#: 信息性 diff 只截断入报告，不参与门禁
MAX_INFO_DIFFS = 20

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


class RealCallerConfigError(RuntimeError):
    """真实模式前置配置不满足（如缺密钥），区别于运行期网络/模型错误。"""


def parse_switch(env_name: str, raw: str) -> str:
    """通用布尔环境开关解析：返回 MODE_REAL/MODE_OFFLINE，非法值抛 ValueError。

    T-054 的 LLM 开关与 T-058 的检索开关共用同一套真值/假值口径。
    """
    value = str(raw).strip().lower()
    if value in _TRUE_VALUES:
        return MODE_REAL
    if value in _FALSE_VALUES:
        return MODE_OFFLINE
    raise ValueError(
        f"环境变量 {env_name} 取值非法：{value!r}；"
        f"允许真值 {sorted(_TRUE_VALUES)} 或假值 {sorted(_FALSE_VALUES - {''})}（含空串）"
    )


def resolve_mode(
    *,
    real_flag: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    """解析运行模式：CLI 旗标优先；否则读环境变量；默认离线。

    非法值直接抛 `ValueError`，避免拼写错误导致意外触网。
    """
    if real_flag:
        return MODE_REAL
    env = os.environ if env is None else env
    return parse_switch(REAL_CALLER_ENV, env.get(REAL_CALLER_ENV, ""))


def ensure_real_configured() -> None:
    """真实模式预检：只校验密钥配置，不构造客户端、不触网。"""
    if not settings.deepseek_api_key:
        raise RealCallerConfigError(
            "缺少 DEEPSEEK_API_KEY：真实模式只从 .env 或环境变量读取密钥，"
            "请先配置；离线冻结基线请勿使用 --real。"
        )


def build_real_caller() -> ModelCaller:
    """构造生产 DeepSeek caller；密钥只来自 settings（.env/环境变量）。"""
    ensure_real_configured()
    return DeepSeekModelCaller()


def new_real_run_dir(
    prefix: str,
    *,
    now: datetime | None = None,
    base: Path | None = None,
) -> Path:
    """返回 `<base>/<prefix>-<UTC紧凑时间戳>`，同秒碰撞追加 -2/-3。

    纯路径函数，不创建目录（约定同 T-051 next_bid_output_dir），由 runner 负责 mkdir。
    """
    base = REAL_EVAL_BASE if base is None else Path(base)
    now = datetime.now(UTC) if now is None else now
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    candidate = base / f"{prefix}-{stamp}"
    if not candidate.exists():
        return candidate
    for suffix in range(2, 10_000):
        candidate = base / f"{prefix}-{stamp}-{suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"真实运行目录防碰撞探测耗尽：{prefix}-{stamp}")
