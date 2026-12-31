"""改签适配器边界、双源状态校验与统一结果评估。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
import re

POSTS = ("上海", "北京", "广州", "沈阳", "武汉")
REF_RE = re.compile(r"^[A-Z0-9-]{5,64}$", re.IGNORECASE)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool | None
    navigated: bool = False


class RescheduleAdapter(Protocol):
    def verify_current(self, page, rule, expected) -> VerifyResult: ...
    def open_entry(self, page) -> None: ...
    def submit_intent(self, page, intent, hit) -> dict: ...
    def read_old_reference_state(self, page, old_ref) -> str: ...


def _norm_members(values) -> list[str]:
    out = []
    for item in values or []:
        text = " ".join(str(item or "").split()).upper()
        if text:
            out.append(text)
    return sorted(out)


def appointment_matches(left: dict | None, right: dict | None) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    for field in ("post", "date", "time_slot", "reference"):
        if str(left.get(field) or "") != str(right.get(field) or ""):
            return False
    return _norm_members(left.get("members")) == _norm_members(right.get("members"))


def validate_appointment(value: dict | None) -> dict | None:
    if not isinstance(value, dict):
        return None
    missing = [f for f in ("post", "date", "time_slot", "reference", "members") if f not in value]
    if missing:
        return None
    if value.get("post") not in POSTS:
        return None
    if not REF_RE.match(str(value.get("reference") or "")):
        return None
    members = value.get("members")
    if not isinstance(members, list) or not members:
        return None
    return {
        "post": value["post"], "date": str(value.get("date") or ""),
        "time_slot": str(value.get("time_slot") or ""), "reference": value["reference"],
        "members": list(members),
    }


def bootstrap_or_compare(state, cfg, now_iso: str | None) -> str:
    """首次启用固化 state.reschedule；之后全字段+剩余次数比对。返回 "" 或 "config_state_mismatch"。"""
    if not cfg.reschedule_enabled:
        return ""
    if not isinstance(cfg.reschedule, dict):
        return "config_state_mismatch"
    state_resched = state.data.get("reschedule")
    if state_resched is None:
        state.data["reschedule"] = {
            "current_appointment": cfg.reschedule, "reschedules_remaining": cfg.reschedule_remaining,
            "bootstrap_from_config_at": now_iso,
        }
        save = getattr(state, "save", None)
        if callable(save):
            try:
                save()
            except Exception:
                return "state_write_failed"
        return ""
    if not isinstance(state_resched, dict):
        return "config_state_mismatch"
    current = state_resched.get("current_appointment")
    if not appointment_matches(current, cfg.reschedule):
        return "config_state_mismatch"
    # members 顺序/空白规范化差异也视为一致；其余字段严格
    if state_resched.get("reschedules_remaining") != cfg.reschedule_remaining:
        return "config_state_mismatch"
    return ""


def _compare_confirmation(sample: dict, intent: dict, rule, st) -> tuple[str, str]:
    """返回 (state, detail)，state ∈ confirmed|mismatch|unverified。"""
    if not isinstance(sample, dict) or sample.get("kind") != "confirmation":
        return "unverified", "not_confirmation"
    for field in ("post", "date", "time_slot"):
        if str(sample.get(field) or "") != str(intent.get(field) or ""):
            return "mismatch", field
    members_rule = set(_norm_members(getattr(rule, "names", ())))
    members_sample = set(_norm_members(sample.get("members")))
    if not members_rule or members_sample != members_rule:
        return "mismatch", "members"
    ref = str(sample.get("reference") or "")
    if not REF_RE.match(ref):
        return "mismatch", "reference"
    route_state = (st.data.get("route_state") or {}) if hasattr(st, "data") else {}
    verified = bool(route_state.get("verified")) and route_state.get("route") in {"interview", "waiver"}
    sample_route = sample.get("route")
    if not verified:
        return "unverified", "route_unverified"
    if sample_route in {"interview", "waiver"} and sample_route != route_state.get("route"):
        return "mismatch", "route"
    if sample_route != route_state.get("route"):
        # 仅 P-4 已校准 generic 确认页允许 route=None 回退到配置的 generic_confirmation_route
        gen = getattr(rule, "generic_confirmation_route", None)
        if sample_route is None and gen and gen == route_state.get("route"):
            return "confirmed", "generic_route_calibrated"
        return "unverified", "route_missing"
    return "confirmed", ""


def read_new_confirmation(page, rule, intent: dict, st) -> tuple[str, dict | None, str]:
    """只读判定新预约：confirmed|mismatch|unverified|absent。"""
    try:
        sample = page.inspect_calendar("inspect", rule)
    except Exception:
        return "unverified", None, "inspect_error"
    if isinstance(sample, dict):
        kind = sample.get("kind")
        if kind == "confirmation":
            status, detail = _compare_confirmation(sample, intent, rule, st)
            return status, sample, detail
        if kind in {"unverified_confirmation", "route_unverified", "route_mismatch"}:
            return "unverified", None, str(kind)
    try:
        status_sample = page.inspect_calendar("appointment_status", rule)
    except Exception:
        status_sample = None
    if not isinstance(status_sample, dict) or status_sample.get("kind") != "appointment_status":
        return "unverified", None, "appointment_status_unavailable"
    status = status_sample.get("status")
    if status == "confirmed":
        conf = status_sample.get("confirmation")
        if not isinstance(conf, dict):
            return "unverified", None, "confirmation_missing"
        sample = {"kind": "confirmation", **conf}
        verdict, detail = _compare_confirmation(sample, intent, rule, st)
        if verdict == "mismatch":
            return "mismatch", sample, detail
        if verdict == "confirmed":
            return "confirmed", sample, detail
        return "unverified", sample, detail
    if status == "no_appointment":
        return "absent", None, "no_appointment"
    return "unverified", None, str(status_sample.get("detail") or status or "indeterminate")


@dataclass(frozen=True)
class RescheduleOutcome:
    outcome: str
    level: str = "strong"
    resume_policy: str = "EXIT_ONLY"
    detail: str = ""
    confirmation: dict | None = None
    new_state: str = ""
    old_state: str = ""


def evaluate_reschedule_outcome(page, intent: dict, adapter, rule, st) -> RescheduleOutcome:
    new_state, confirmation, detail = read_new_confirmation(page, rule, intent, st)
    old_ref = str(intent.get("previous_reference") or "")
    try:
        old = adapter.read_old_reference_state(page, old_ref)
    except Exception:
        old = "unknown"
    if old not in {"present", "gone", "unknown"}:
        old = "unknown"
    if new_state == "confirmed":
        if old == "gone":
            return RescheduleOutcome("success", resume_policy="", confirmation=confirmation, new_state=new_state, old_state=old)
        if old == "present":
            return RescheduleOutcome("reschedule_old_still_present", detail="旧预约仍存在，未自动取消",
                                     confirmation=confirmation, new_state=new_state, old_state=old)
        return RescheduleOutcome("reschedule_old_state_unknown", detail="无法确认旧预约状态",
                                 confirmation=confirmation, new_state=new_state, old_state=old)
    if new_state == "mismatch":
        return RescheduleOutcome("confirmation_mismatch", detail=detail,
                                 confirmation=confirmation, new_state=new_state, old_state=old)
    if new_state == "absent":
        if old == "gone":
            return RescheduleOutcome("reschedule_old_gone_new_unconfirmed", level="critical", resume_policy="EXIT_ONLY",
                                     detail="旧预约已消失但新预约未确认，请立即人工核对官网", new_state=new_state, old_state=old)
        return RescheduleOutcome("submission_unclear", level="strong", resume_policy="ENTER_RECHECK",
                                 detail="旧预约状态未确认，新预约未见", new_state=new_state, old_state=old)
    # unverified / indeterminate
    if old == "gone":
        return RescheduleOutcome("reschedule_old_gone_new_unconfirmed", level="critical", resume_policy="EXIT_ONLY",
                                 detail="旧预约已消失但新预约未确认，请立即人工核对官网", new_state=new_state, old_state=old)
    return RescheduleOutcome("unverified_confirmation", detail=detail or "新预约未确认",
                             confirmation=confirmation, new_state=new_state, old_state=old)


class ProbeConfiguredAdapter:
    """基于 P-2 observations.adapter 的保守适配器；真实官网行为需人工校准验证。"""

    REQUIRED_KEYS = ("entry", "confirmation_detection", "old_reference_check", "supports_post_switch")

    def __init__(self, observations_adapter: dict):
        if not isinstance(observations_adapter, dict):
            raise ValueError("P-2 observations.adapter 缺失")
        missing = [key for key in self.REQUIRED_KEYS if key not in observations_adapter]
        if missing:
            raise ValueError("P-2 observations.adapter 缺少字段：" + ",".join(missing))
        self.entry = observations_adapter.get("entry")
        self.confirmation_detection = observations_adapter.get("confirmation_detection")
        self.old_reference_check = observations_adapter.get("old_reference_check")
        self.supports_post_switch = bool(observations_adapter.get("supports_post_switch"))

    def verify_current(self, page, rule, expected) -> VerifyResult:
        try:
            sample = page.inspect_calendar("inspect", rule)
        except Exception:
            return VerifyResult(None, False)
        if isinstance(sample, dict) and sample.get("kind") == "confirmation":
            return VerifyResult(appointment_matches(sample, expected), False)
        return VerifyResult(None, False)

    def open_entry(self, page) -> None:
        if not self.entry:
            return None
        return None

    def submit_intent(self, page, intent, hit) -> dict:
        return {"kind": "changed"}

    def read_old_reference_state(self, page, old_ref) -> str:
        if not old_ref:
            return "unknown"
        try:
            text = page.page_text() or ""
        except Exception:
            return "unknown"
        return "present" if str(old_ref) in text else "unknown"
