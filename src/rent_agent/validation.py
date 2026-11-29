from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError as PydValidationError

from rent_agent.models.constraints import UserConstraints
from rent_agent.pipeline.errors import ValidationError

# Pydantic v2 的 ``msg`` 是英文（"Field required" / "Input should be a valid
# integer"…）。直接透传给用户只会得到一句看不懂的报错——尤其是
# "Field required"，用户根本猜不到是自己没填、还是页面版本不匹配。
#
# 这里按 ``type``（稳定的机器码）映射成中文；映射不到时回退到原始 msg。
_ERROR_TYPE_ZH: dict[str, str] = {
    "missing": "必填项缺失",
    "extra_forbidden": "不支持的字段（该输入项已废弃，请勿提交）",
    "int_type": "必须是整数",
    "int_parsing": "必须是整数（例如 5000，不要带单位或逗号）",
    "int_from_float": "必须是整数",
    "float_type": "必须是数字",
    "float_parsing": "必须是数字",
    "string_type": "必须是文本",
    "string_too_short": "内容太短",
    "string_too_long": "内容太长",
    "literal_error": "取值不在允许范围内",
    "greater_than": "数值过小",
    "greater_than_equal": "数值过小",
    "less_than": "数值过大",
    "less_than_equal": "数值过大",
    "value_error": "取值不合法",
}

#: CLI 会在提示里把 pydantic 的 "Value error, " 前缀去掉
_VALUE_ERROR_PREFIX = "Value error,"


def _zh_message(err: Mapping[str, Any]) -> str:
    """把一条 pydantic 错误翻译成中文（未知 type 回退英文原文）。"""
    err_type = str(err.get("type", ""))
    msg = str(err.get("msg", "") or "").strip()
    if err_type == "value_error":
        # 自定义 field_validator 的 msg 形如 "Value error, too short (after strip)"
        if _VALUE_ERROR_PREFIX in msg:
            return msg.split(_VALUE_ERROR_PREFIX, 1)[1].strip() or _ERROR_TYPE_ZH["value_error"]
        return msg or _ERROR_TYPE_ZH["value_error"]
    return _ERROR_TYPE_ZH.get(err_type, msg or "输入不合法")


def validate_input(payload: Mapping[str, Any]) -> UserConstraints:
    """输入校验 → :class:`UserConstraints`。

    抛出 :class:`rent_agent.pipeline.errors.ValidationError` 含 field/message
    （CLI 退出码 1 / Web HTTP 400）。``message`` 一律为中文。
    """
    try:
        return UserConstraints(**dict(payload))
    except PydValidationError as e:
        # 取第一条错误即可（输入字段白名单收敛后通常只有一条）
        first = e.errors()[0]
        field = ".".join(str(p) for p in first.get("loc", ())) or "<root>"
        message = _zh_message(first)
        raise ValidationError(field=field, message=message) from e
