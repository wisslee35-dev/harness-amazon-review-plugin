"""
确定性数字防幻觉护栏（audit_numbers）。

核心铁律「AI 只解读不算数」：
1. 递归收集本轮已调用确定性业务工具返回的真实数字集合（Ground Truth）；
2. 从模型草稿中剥离日期、单号、SKU 编码、商品规格、列表序号等非指标数字；
3. 严格核验：
   - 未调工具却输出业务数字 → 拦截（防凭空编数）
   - 出现工具返回中不存在的指标数值（超出四舍五入容差） → 拦截并列出异常数字，触发自动打回重算！
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AuditResult:
    passed: bool
    reason: str
    verified_numbers: list[float] = field(default_factory=list)
    unverified_numbers: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "reason": self.reason,
            "verified_numbers": self.verified_numbers,
            "unverified_numbers": self.unverified_numbers,
        }


_NUM_PATTERN = re.compile(r"(?<![A-Za-z0-9_])(-?\d{1,3}(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?)(?![A-Za-z0-9_])")


def _collect_numbers_from_obj(obj: Any, bag: set[float]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        bag.add(float(obj))
        bag.add(abs(float(obj)))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in {"detail", "reason"} and isinstance(v, str):
                for m in _NUM_PATTERN.findall(v):
                    try:
                        val = float(m.replace(",", ""))
                        bag.add(val)
                        bag.add(abs(val))
                    except ValueError:
                        pass
            else:
                _collect_numbers_from_obj(v, bag)
    elif isinstance(obj, list):
        for item in obj:
            _collect_numbers_from_obj(item, bag)


def _strip_non_metric_tokens(text: str) -> str:
    cleaned = text
    cleaned = re.sub(r"\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b", " ", cleaned)
    cleaned = re.sub(r"\b(?:PO|NW)-[A-Za-z0-9-]+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b\d+(?:\.\d+)?\s*(?:cm|mm|L|BTU)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bMP\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?:近|前|过去|超过)?\s*\d+\s*(?:天|日|周|个月|条|项|个站点|个SKU|款)", " ", cleaned)
    cleaned = re.sub(r"\bTop\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"第\s*\d+\s*(?:名|位|步|点|条)", " ", cleaned)
    cleaned = re.sub(r"(?m)^\s*\d+[\.\)、]\s*", "", cleaned)
    return cleaned


def extract_claimed_numbers(text: str) -> list[float]:
    cleaned = _strip_non_metric_tokens(text)
    nums: list[float] = []
    for raw in _NUM_PATTERN.findall(cleaned):
        try:
            nums.append(float(raw.replace(",", "")))
        except ValueError:
            continue
    return nums


def _is_matched(val: float, ground_truth: set[float]) -> bool:
    for gt in ground_truth:
        if abs(val - gt) <= 0.06:
            return True
        if gt != 0 and abs(val - gt) / abs(gt) <= 0.005:
            return True
    return False


def audit_numbers(answer_text: str, tool_outputs: list[Any], tool_called: bool) -> AuditResult:
    """校验 AI 回复中出现的所有业务指标数值是否均有确定性工具数据支撑。"""
    claimed = extract_claimed_numbers(answer_text)
    if not claimed:
        return AuditResult(passed=True, reason="回复中不含需核对的业务指标数字")

    if not tool_called:
        return AuditResult(
            passed=False,
            reason="未调用任何业务工具却输出了具体业务数字，疑似凭空编数，已拦截打回",
            unverified_numbers=claimed,
        )

    ground_truth: set[float] = set()
    _collect_numbers_from_obj(tool_outputs, ground_truth)

    verified: list[float] = []
    unverified: list[float] = []
    for num in claimed:
        if _is_matched(num, ground_truth):
            verified.append(num)
        else:
            unverified.append(num)

    if unverified:
        return AuditResult(
            passed=False,
            reason=f"发现 {len(unverified)} 个未经确定性工具验证的异常数字，已触发打回重算",
            verified_numbers=verified,
            unverified_numbers=unverified,
        )

    return AuditResult(
        passed=True,
        reason=f"全部 {len(verified)} 个业务数字均通过确定性工具数据核对",
        verified_numbers=verified,
        unverified_numbers=[],
    )
