"""采样课程演练的封卷 / 解封核验链（完全离线，仅标准库）。

本模块把 fwstack 的离线解释器回放作为“样本从哪次模拟服务得到”的唯一事实
来源，落实采样课程演练的签认规则：

* 封卷中的每张签条都要按其引用的交付配置与事件列**重新回放**，不采信导入的
  声称记录；回放真实给出每次服务的开始、结束、完成与否，以及被哪一类更高
  优先级服务打断（含嵌套区间与未打断连续段长度）。
* 样本必须属于授课方给出的**同一登记**：带班段任务 + 板组件登记，并绑定交付
  配置里的程序/板卡指纹、模式与栈接法。换前台班（换人、换段号）本身不改登记；
  任务或板组件登记被现场更换（含源文件指纹变化）时，旧样本不能为新段签认。
* 独立性以“一次真实服务开始”为键：同一次长服务拆出的多个回执、或同一服务被
  重复导入成多张签条，只算**一个**来源样本；两次分别开始（哪怕载荷完全相同、
  哪怕是两次独立回放）分别计为独立样本。
* 实验长单独签署实际解封要求：每个指定类需要几份独立样本、最短连续无打断
  服务拍数（微秒）、开始/结束检查窗口。支持课前不可挪用的预留拍（回放核对、
  不得转类；被更高优先事项占用即预留失败，在岗样本仍须另核），也支持回放后
  选取；发现断续/不足只能合法延期或补真实跑（带授权记录的新回放）。
* 只有本轮兑现整组要求才允许发教学包并出具**发包回单**；回单内嵌同一证明的
  摘要与证据摘要，``verify-receipt`` 可仅凭回单（及其引用的包内材料）重新
  回放、复算同一证明。

所有服务都来自模拟板离线回放；板未接触任何真实仪器。

包内课程清单契约（``course.json``，schema ``fwstack/drill-course/v1``）见
``examples/course/bundles/*/course.json`` 与 ``examples/course/README.md``。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .deliver import load_config
from .interpreter import ReplayError, replay
from .model import HIGH, LOW, SHARED

SCHEMA_COURSE = "fwstack/drill-course/v1"
SCHEMA_SEAL = "fwstack/drill-seal/v1"
SCHEMA_RECEIPT = "fwstack/drill-receipt/v1"

FW_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_RANK = {HIGH: 2, LOW: 1}

# 结论码（供评估人/测试稳定断言）
CODE_OK = "UNSEALED"
CODE_BLOCKED = "REQUIREMENTS_NOT_FULFILLED"
CODE_NO_CATEGORY = "NO_REQUIRED_CATEGORIES"
CODE_SIGNATURE = "REQUIREMENT_SIGNATURE_INVALID"
CODE_REGISTRATION = "REGISTRATION_MISMATCH"
CODE_WINDOW = "WINDOW_OUT_OF_RANGE"
CODE_CONTINUITY = "CONTINUOUS_SEGMENT_TOO_SHORT"
CODE_INTERRUPTED = "SERVICE_INTERRUPTED"
CODE_DUPLICATE = "DUPLICATE_SOURCE_SERVICE"
CODE_RESERVATION_LOST = "RESERVED_BEAT_LOST"
CODE_RUN_ERROR = "REPLAY_UNAVAILABLE"


class DrillError(Exception):
    """课程清单或回单无法处理（区别于“核验不通过”的业务结论）。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical(obj) -> str:
    """确定性 JSON 文本：键排序、无空白、不转义中文。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def digest_obj(obj) -> str:
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def short_digest(obj, n: int = 16) -> str:
    return digest_obj(obj)[:n]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso(now: str | None) -> str:
    return now or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _resolve_under(base: str, rel: str) -> str:
    return rel if os.path.isabs(rel) else os.path.join(base, rel)


def bundle_path(bundle_dir: str, rel: str) -> str:
    return _resolve_under(bundle_dir, rel)


def sign_requirement(req: dict, signer: str | None = None) -> str:
    """对要求内容（不含 signature 字段）做离线签名：SIG-<sha256 前 20 位>。"""
    body = {k: v for k, v in req.items() if k != "signature"}
    if signer is not None:
        body = dict(body)
        body["signed_by"] = signer
    return "SIG-" + hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()[:20]


def verify_requirement_signature(req: dict) -> bool | None:
    """返回 None=未签名（可选）；True/False=签名是否自洽。"""
    sig = req.get("signature")
    if not sig:
        return None
    return sign_requirement(req) == sig


# ---------------------------------------------------------------------------
# 登记
# ---------------------------------------------------------------------------

@dataclass
class Registration:
    """带班段的任务 + 板组件登记；identity 是跨签认的同一登记判据。"""
    course_id: str = ""
    segment_id: str = ""
    provided_by: str = ""               # 授课方（给出带班段任务与板组件登记）
    task_id: str = ""
    task_name: str = ""
    board_name: str = ""
    board_components: tuple[str, ...] = ()
    mode: str = "SAMPLE"
    stack_model: str = SHARED
    program_fingerprint: str = ""
    board_fingerprint: str = ""
    config_path: str | None = None

    def identity(self) -> str:
        material = {
            "task_id": self.task_id,
            "task_name": self.task_name,
            "board_name": self.board_name,
            "board_components": sorted(self.board_components),
            "mode": self.mode,
            "stack_model": self.stack_model,
            "program_fingerprint": self.program_fingerprint,
            "board_fingerprint": self.board_fingerprint,
        }
        return "REG-" + short_digest(material, 16)

    def to_dict(self) -> dict:
        return {
            "course_id": self.course_id,
            "segment_id": self.segment_id,
            "provided_by": self.provided_by,
            "task_id": self.task_id,
            "task_name": self.task_name,
            "board_name": self.board_name,
            "board_components": list(self.board_components),
            "mode": self.mode,
            "stack_model": self.stack_model,
            "program_fingerprint": self.program_fingerprint,
            "board_fingerprint": self.board_fingerprint,
            "config_path": self.config_path,
            "registration_id": self.identity(),
        }


def registration_from_data(data: dict | None, bundle_dir: str,
                           fallback_config: str | None = None,
                           course_id: str = "", segment_id: str = "") -> Registration:
    """从清单里的 registration 块构造登记，并从交付配置读取源指纹。

    配置内部的程序/板卡相对路径由 fwstack 按回放基址解析；这里只读取配置
    自身携带的指纹与栈接法，指纹在真正回放时还会再被 verify_fingerprints 核一遍。
    """
    data = data or {}
    cfg_rel = data.get("config") or fallback_config
    cfg = None
    if cfg_rel:
        cfg_path = bundle_path(bundle_dir, cfg_rel)
        cfg = load_config(cfg_path)
    reg = Registration(
        course_id=data.get("course_id", course_id),
        segment_id=data.get("segment_id", segment_id),
        provided_by=data.get("provided_by", ""),
        task_id=data.get("task_id", ""),
        task_name=data.get("task_name", ""),
        board_name=data.get("board_name") or (cfg["board"]["name"] if cfg else ""),
        board_components=tuple(data.get("board_components", [])),
        mode=data.get("mode") or (next(iter(cfg["modes"])) if cfg and cfg.get("modes") else "SAMPLE"),
        stack_model=(cfg.get("stack_model", SHARED) if cfg else data.get("stack_model", SHARED)),
        program_fingerprint=(cfg["program"]["fingerprint"] if cfg else data.get("program_fingerprint", "")),
        board_fingerprint=(cfg["board"]["fingerprint"] if cfg else data.get("board_fingerprint", "")),
        config_path=cfg_rel,
    )
    return reg


# ---------------------------------------------------------------------------
# 回放取证与服务切分
# ---------------------------------------------------------------------------

@dataclass
class Interruption:
    level: str
    seq: int
    arrival: int
    started: int
    finished: int
    duration_us: int
    kind: str = "higher_priority"

    def to_dict(self) -> dict:
        return asdict_safe(self)


@dataclass
class Service:
    """一次真实的中断服务开始→结束（对应一条 EventRecord 及其嵌套关系）。"""
    run_id: str
    seq: int
    level: str
    arrival: int
    started: int | None
    finished: int | None
    state: str
    completed: bool
    duration_us: int | None
    continuous_segments: list[list[int]]
    longest_continuous_us: int
    interruptions: list[Interruption]
    service_key: str                 # 来源服务身份：run 内第 seq 次开始
    fact_digest: str                 # 该服务回放事实的内容摘要

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "level": self.level,
            "arrival": self.arrival,
            "started": self.started,
            "finished": self.finished,
            "state": self.state,
            "completed": self.completed,
            "duration_us": self.duration_us,
            "continuous_segments": self.continuous_segments,
            "longest_continuous_us": self.longest_continuous_us,
            "interruptions": [i.to_dict() for i in self.interruptions],
            "service_key": self.service_key,
            "fact_digest": self.fact_digest,
        }


def asdict_safe(obj):
    from dataclasses import asdict
    return asdict(obj)


def _free_segments(start: int, end: int, blocked: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """从 [start,end] 中扣掉被打断区间，返回剩余连续段。"""
    cuts = sorted((max(a, start), min(b, end)) for a, b in blocked
                  if b > start and a < end)
    segments: list[tuple[int, int]] = []
    cur = start
    for a, b in cuts:
        if a > cur:
            segments.append((cur, a))
        cur = max(cur, b)
    if cur < end:
        segments.append((cur, end))
    return segments


def extract_services(result, run_id: str) -> list[Service]:
    """把一次回放结果切成“服务”，并由记录区间的嵌套关系核实打断类型。

    解释器是单线程抢占式 VM：高优先级 ISR 只能在低优先级服务内部的开放点
    进入，因此记录区间严格嵌套；包含于本服务区间内、优先级更高的已服务
    记录就是打断它的那次更高优先服务。
    """
    services: list[Service] = []
    for rec in sorted(result.records, key=lambda r: r.seq):
        interruptions: list[Interruption] = []
        if rec.started is not None and rec.finished is not None and rec.state == "served":
            for other in result.records:
                if other.seq == rec.seq or other.started is None or other.finished is None:
                    continue
                if _RANK.get(other.level, 0) <= _RANK.get(rec.level, 0):
                    continue
                if other.started >= rec.started and other.finished <= rec.finished:
                    interruptions.append(Interruption(
                        level=other.level, seq=other.seq, arrival=other.arrival,
                        started=other.started, finished=other.finished,
                        duration_us=other.finished - other.started,
                    ))
        interruptions.sort(key=lambda i: i.started)
        segments = _free_segments(
            rec.started or 0, rec.finished or 0,
            [(i.started, i.finished) for i in interruptions],
        ) if rec.started is not None and rec.finished is not None else []
        longest = max((b - a for a, b in segments), default=0)
        duration = (rec.finished - rec.started
                    if rec.started is not None and rec.finished is not None else None)
        svc = Service(
            run_id=run_id, seq=rec.seq, level=rec.level, arrival=rec.arrival,
            started=rec.started, finished=rec.finished, state=rec.state,
            completed=rec.state == "served" and rec.finished is not None,
            duration_us=duration,
            continuous_segments=[[a, b] for a, b in segments],
            longest_continuous_us=longest,
            interruptions=interruptions,
            service_key=f"{run_id}#{rec.seq}",
            fact_digest="",
        )
        svc.fact_digest = digest_obj(svc.to_dict())
        services.append(svc)
    return services


@dataclass
class RunEvidence:
    run_id: str
    config_ref: str
    events_ref: str | None
    mode: str
    base_dir: str
    cfg: dict | None = None
    events: list = field(default_factory=list)
    error: str | None = None
    result: object | None = None
    services: list[Service] = field(default_factory=list)
    replay_digest: str = ""

    def replay_payload(self) -> dict:
        if self.result is None:
            return {"run_id": self.run_id, "error": self.error}
        from dataclasses import asdict
        return {
            "run_id": self.run_id,
            "config_ref": self.config_ref,
            "events": self.events,
            "mode": self.mode,
            "ok": self.result.ok,
            "finished_at": self.result.finished_at,
            "peak_bytes": self.result.peak_bytes,
            "capacity_bytes": self.result.capacity_bytes,
            "violations": self.result.violations,
            "records": [asdict(r) for r in self.result.records],
            "trace": self.result.trace,
        }

    def to_evidence_dict(self) -> dict:
        payload = self.replay_payload()
        payload["replay_digest"] = self.replay_digest
        payload["services"] = [s.to_dict() for s in self.services]
        return payload


def _replay_base_for(cfg: dict, bundle_dir: str) -> str:
    """选一个能让配置内程序/板卡相对路径都存在的回放基址。

    优先课程清单目录（包内自包含 sources），其次 fwstack 仓库根，再次 cwd。
    """
    candidates = [bundle_dir, FW_ROOT, os.getcwd()]
    for base in candidates:
        prog = cfg.get("program", {}).get("path", "")
        board = cfg.get("board", {}).get("path", "")
        if os.path.exists(_resolve_under(base, prog)) and \
                os.path.exists(_resolve_under(base, board)):
            return base
    return bundle_dir


def execute_run(run_spec: dict, bundle_dir: str) -> RunEvidence:
    """按 run 声明重新离线回放；任何失败都落成 evidence.error，不抛出。"""
    run_id = str(run_spec.get("run_id") or "")
    cfg_ref = run_spec.get("config")
    ev = RunEvidence(run_id=run_id, config_ref=str(cfg_ref or ""),
                     events_ref=run_spec.get("events") if isinstance(run_spec.get("events"), str) else None,
                     mode=run_spec.get("mode", ""), base_dir=bundle_dir)
    if not cfg_ref:
        ev.error = "run 缺少 config 引用"
        ev.replay_digest = digest_obj(ev.replay_payload())
        return ev
    try:
        cfg_path = bundle_path(bundle_dir, str(cfg_ref))
        ev.cfg = load_config(cfg_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        ev.error = f"交付配置无法加载: {exc}"
        ev.replay_digest = digest_obj(ev.replay_payload())
        return ev

    events_spec = run_spec.get("events")
    try:
        if isinstance(events_spec, str):
            with open(bundle_path(bundle_dir, events_spec), "r", encoding="utf-8") as fh:
                ev.events = json.load(fh)
        elif isinstance(events_spec, list):
            ev.events = events_spec
        else:
            raise DrillError("run.events 必须是路径或事件列表")
    except (OSError, json.JSONDecodeError, DrillError) as exc:
        ev.error = f"事件列无法读取: {exc}"
        ev.replay_digest = digest_obj(ev.replay_payload())
        return ev

    ev.mode = ev.mode or next(iter(ev.cfg.get("modes", {})), "SAMPLE")
    ev.base_dir = _replay_base_for(ev.cfg, bundle_dir)
    try:
        ev.result = replay(ev.cfg, ev.events, mode=ev.mode, base_dir=ev.base_dir)
    except ReplayError as exc:
        ev.error = f"离线回放被拒绝: {exc}"
        ev.replay_digest = digest_obj(ev.replay_payload())
        return ev
    except (OSError, KeyError, ValueError) as exc:  # 源文件缺失/指纹路径等
        ev.error = f"离线回放失败: {type(exc).__name__}: {exc}"
        ev.replay_digest = digest_obj(ev.replay_payload())
        return ev

    ev.services = extract_services(ev.result, run_id)
    ev.replay_digest = digest_obj(ev.replay_payload())
    return ev


def resolve_service(run: RunEvidence, selector: dict | None) -> Service | None:
    """按签条里的 service 选择器在回放服务中定位唯一一次真实开始。"""
    services = run.services
    if selector is None:
        served = [s for s in services if s.completed] or services
        return served[0] if len(served) == 1 else None
    if "seq" in selector:
        for s in services:
            if s.seq == int(selector["seq"]):
                return s
        return None
    if "service_key" in selector:
        for s in services:
            if s.service_key == selector["service_key"]:
                return s
        return None
    if "level" in selector:
        matches = [s for s in services if s.level == selector["level"]]
        if "started" in selector:
            matches = [s for s in matches if s.started == int(selector["started"])]
        if len(matches) == 1:
            return matches[0]
    return None


# ---------------------------------------------------------------------------
# 要求规格
# ---------------------------------------------------------------------------

def normalize_category(spec: dict) -> dict:
    category = str(spec["category"])
    level = spec.get("level") or category
    if level not in _RANK:
        raise DrillError(f"指定类 {category!r} 映射的回放等级 {level!r} 非法（只能 high/low）")
    forbid = spec.get("forbid_interrupt_by")
    if forbid is None:
        forbid = (HIGH,) if level == LOW else ()
    return {
        "category": category,
        "need": max(0, int(spec.get("need", 0))),
        "level": level,
        "min_continuous_us": int(spec.get("min_continuous_us", 0)),
        "require_uninterrupted": bool(spec.get("require_uninterrupted", True)),
        "forbid_interrupt_by": tuple(forbid),
        "window": spec.get("window"),
        "note": spec.get("note", ""),
    }


def effective_requirements(manifest: dict) -> tuple[dict, list[dict], list[str]]:
    """合并实验长签署的基础要求与现场加类/改窗等修正案。

    返回 (生效要求, 签署链摘要, 签名问题)。修正案按顺序应用：
    ``categories`` 整体替换；``add_categories`` 按类名合并；``window`` 覆盖。
    """
    req = copy.deepcopy(manifest.get("requirements") or {})
    problems: list[str] = []
    sig_ok = verify_requirement_signature(req)
    if sig_ok is False:
        problems.append("基础解封要求签名不自洽")

    categories = [normalize_category(c) for c in req.get("categories", [])]
    window = req.get("window") or {"start_us": 0, "end_us": None}
    chain: list[dict] = []
    for am in manifest.get("amendments", []) or []:
        if not isinstance(am, dict):
            continue
        sig = verify_requirement_signature(am)
        if sig is False:
            problems.append(f"修正案 {am.get('id', '?')} 签名不自洽")
        patch = am.get("patch") if isinstance(am.get("patch"), dict) else am
        am_cats = None
        if "categories" in patch:
            am_cats = [normalize_category(c) for c in patch["categories"]]
            categories = am_cats
        if "add_categories" in patch:
            merged = {c["category"]: c for c in categories}
            for c in patch["add_categories"]:
                nc = normalize_category(c)
                merged[nc["category"]] = nc
            categories = list(merged.values())
            am_cats = categories
        if "window" in patch:
            window = patch["window"]
        chain.append({
            "id": am.get("id", ""),
            "signed_by": am.get("signed_by", ""),
            "signed_at": am.get("signed_at", ""),
            "reason": am.get("reason", ""),
            "digest": short_digest({k: v for k, v in am.items() if k != "signature"}, 12),
            "signature_ok": sig,
            "categories_after": [c["category"] for c in categories],
            "window_after": window,
        })
    effective = {
        "signed_by": req.get("signed_by", ""),
        "signed_at": req.get("signed_at", ""),
        "signing_note": req.get("signing_note", ""),
        "window": window,
        "categories": categories,
        "used_sample_registry": req.get("used_sample_registry", []),
    }
    return effective, chain, problems


# ---------------------------------------------------------------------------
# 核验
# ---------------------------------------------------------------------------

@dataclass
class Sample:
    sample_id: str
    category: str
    run_id: str
    service: Service
    registration_id: str
    slip_ids: list[str] = field(default_factory=list)
    receipt_ids: list[str] = field(default_factory=list)
    claim_count: int = 1
    qualification: dict = field(default_factory=dict)
    reservation_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "sample_id": self.sample_id,
            "category": self.category,
            "run_id": self.run_id,
            "registration_id": self.registration_id,
            "slip_ids": self.slip_ids,
            "receipt_ids": self.receipt_ids,
            "claim_count": self.claim_count,
            "reservation_id": self.reservation_id,
            "service": self.service.to_dict(),
            "qualification": self.qualification,
        }


def _window_checks(service: Service, window: dict) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    ws = int(window.get("start_us", 0))
    we = window.get("end_us")
    start_ok = service.started is not None and service.started >= ws
    end_ok = we is None or (service.finished is not None and service.finished <= int(we))
    if not start_ok:
        reasons.append(f"{CODE_WINDOW}:started={service.started}<start={ws}")
    if not end_ok:
        reasons.append(f"{CODE_WINDOW}:finished={service.finished}>end={we}")
    return start_ok and end_ok, reasons


def qualify_service(service: Service, *, run_error: str | None,
                    sample_reg_id: str, course_reg_id: str,
                    cat: dict) -> tuple[dict, list[str]]:
    """对一次真实服务按某指定类要求做全部检查，返回 (检查布尔表, 原因码)。"""
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    checks["replay_executed"] = run_error is None
    if run_error is not None:
        reasons.append(f"{CODE_RUN_ERROR}:{run_error}")

    checks["service_completed"] = service.completed
    if not service.completed:
        reasons.append(f"SERVICE_NOT_COMPLETED:state={service.state}")

    checks["registration_match"] = sample_reg_id == course_reg_id
    if not checks["registration_match"]:
        reasons.append(f"{CODE_REGISTRATION}:sample={sample_reg_id}!=course={course_reg_id}")

    checks["level_match"] = service.level == cat["level"]
    if not checks["level_match"]:
        reasons.append(f"CATEGORY_LEVEL_MISMATCH:service={service.level}!=required={cat['level']}")

    window = cat.get("window") or {}
    if not window:
        # 类上未单独给窗口时由调用方并入课程窗口；这里给宽松默认，
        # 真正的课程窗口在 evaluate 时通过 cat 副本注入。
        window = {"start_us": 0, "end_us": None}
    wok, wreasons = _window_checks(service, window)
    checks["window_in_range"] = wok
    reasons.extend(wreasons)

    cont_ok = service.longest_continuous_us >= cat["min_continuous_us"]
    checks["continuous_segment"] = cont_ok
    if not cont_ok:
        reasons.append(
            f"{CODE_CONTINUITY}:longest={service.longest_continuous_us}us"
            f"<required={cat['min_continuous_us']}us"
        )

    bad = [i for i in service.interruptions if i.level in cat["forbid_interrupt_by"]]
    if cat["require_uninterrupted"] and service.interruptions:
        levels = sorted({i.level for i in service.interruptions})
        checks["uninterrupted"] = False
        reasons.append(f"{CODE_INTERRUPTED}:by={','.join(levels)}")
    elif bad:
        checks["uninterrupted"] = False
        reasons.append(f"{CODE_INTERRUPTED}:by={','.join(sorted({i.level for i in bad}))}")
    else:
        checks["uninterrupted"] = True

    checks["legal"] = not reasons
    return checks, reasons


@dataclass
class CourseEvaluation:
    bundle_dir: str
    manifest: dict
    course_reg: Registration
    requirements: dict
    requirement_chain: list[dict]
    integrity_problems: list[str]
    runs: dict[str, RunEvidence]
    claims: list[dict]
    samples: list[Sample]
    duplicate_groups: list[dict]
    reservation_audit: list[dict]
    extension_audit: list[dict]
    category_results: dict[str, dict]
    verdict: dict
    generated_at: str

    def to_seal(self) -> dict:
        return build_seal(self)


def evaluate_bundle(manifest: dict, bundle_dir: str, now: str | None = None) -> CourseEvaluation:
    """执行整条核验链并给出结论（不写文件）。"""
    generated_at = _now_iso(now)
    if manifest.get("schema") != SCHEMA_COURSE:
        raise DrillError(
            f"course.json schema 应为 {SCHEMA_COURSE}，实际 {manifest.get('schema')!r}"
        )

    requirements, chain, sig_problems = effective_requirements(manifest)
    cats = requirements["categories"]
    course_window = requirements["window"]

    # 课程窗口注入到未自带窗口的类规格（“服务卷都在同一获准窗口”）
    for c in cats:
        if not c.get("window"):
            c["window"] = course_window

    # ---- 执行全部 run（离线重新回放）-------------------------------------
    runs: dict[str, RunEvidence] = {}
    for run_spec in manifest.get("runs", []) or []:
        rid = str(run_spec.get("run_id") or "")
        if not rid:
            continue
        runs[rid] = execute_run(run_spec, bundle_dir)

    # ---- 当前带班段登记 ---------------------------------------------------
    reg_data = manifest.get("registration") or {}
    default_cfg = reg_data.get("config") or (
        manifest["runs"][0].get("config") if manifest.get("runs") else None)
    course_reg = registration_from_data(
        reg_data, bundle_dir, fallback_config=default_cfg,
        course_id=manifest.get("course_id", ""), segment_id=manifest.get("segment_id", ""),
    )
    course_reg_id = course_reg.identity()

    # ---- 解析签条/回执 -> 服务声明，并按来源服务去重 ----------------------
    claims: list[dict] = []
    groups: dict[tuple[str, int], dict] = {}

    def add_claim(*, slip_id: str, category: str, run_id: str,
                  selector: dict | None, receipt_id: str | None):
        run = runs.get(run_id)
        claim = {"slip_id": slip_id, "category": category, "run_id": run_id,
                 "receipt_id": receipt_id, "selector": selector or {},
                 "service_key": None, "error": None}
        if run is None:
            claim["error"] = f"签条引用了未在 runs 中声明的模拟服务 {run_id!r}"
            claims.append(claim)
            return
        if run.error:
            claim["error"] = run.error
            claims.append(claim)
            return
        svc = resolve_service(run, selector)
        if svc is None:
            claim["error"] = "在回放记录中找不到选择器对应的真实服务"
            claims.append(claim)
            return
        claim["service_key"] = svc.service_key
        claims.append(claim)
        key = (run_id, svc.seq)
        g = groups.setdefault(key, {
            "run_id": run_id, "seq": svc.seq, "service": svc,
            "slip_ids": [], "receipt_ids": [], "categories": set(),
            "claim_count": 0,
        })
        g["claim_count"] += 1
        if slip_id and slip_id not in g["slip_ids"]:
            g["slip_ids"].append(slip_id)
        if receipt_id and receipt_id not in g["receipt_ids"]:
            g["receipt_ids"].append(receipt_id)
        g["categories"].add(category)

    for slip in manifest.get("slips", []) or []:
        slip_id = str(slip.get("slip_id", ""))
        category = str(slip.get("category", ""))
        run_id = str(slip.get("run_id", ""))
        receipts = slip.get("receipts") or []
        receipt_targets = [r for r in receipts if isinstance(r, dict) and r.get("service")]
        if receipt_targets:
            for r in receipt_targets:
                add_claim(slip_id=slip_id, category=category, run_id=run_id,
                          selector=r.get("service"), receipt_id=str(r.get("receipt_id", "")))
        else:
            for r in receipts:
                add_claim(slip_id=slip_id, category=category, run_id=run_id,
                          selector=slip.get("service"),
                          receipt_id=str(r.get("receipt_id", "")) if not isinstance(r, dict)
                          else str(r.get("receipt_id", "")))
            if not receipts:
                add_claim(slip_id=slip_id, category=category, run_id=run_id,
                          selector=slip.get("service"), receipt_id=None)

    # ---- 分组 -> 样本（同一来源服务只算一个独立样本）---------------------
    samples: list[Sample] = []
    duplicate_groups: list[dict] = []
    for key in sorted(groups, key=lambda k: (k[0], k[1])):
        g = groups[key]
        run = runs[g["run_id"]]
        run_reg_data = (manifest_run_registration(manifest, g["run_id"]))
        run_reg = registration_from_data(
            run_reg_data, bundle_dir,
            fallback_config=next((rs.get("config") for rs in manifest.get("runs", [])
                                  if str(rs.get("run_id")) == g["run_id"]), None),
            course_id=manifest.get("course_id", ""),
            segment_id=manifest.get("segment_id", ""),
        ) if run_reg_data else course_reg
        reg_id = run_reg.identity()
        categories_claimed = sorted(g["categories"])
        primary_category = categories_claimed[0] if categories_claimed else ""
        sample = Sample(
            sample_id="SAM-" + short_digest(
                {"key": list(key), "fact": g["service"].fact_digest, "reg": reg_id}, 12),
            category=primary_category,
            run_id=g["run_id"],
            service=g["service"],
            registration_id=reg_id,
            slip_ids=list(g["slip_ids"]),
            receipt_ids=list(g["receipt_ids"]),
            claim_count=g["claim_count"],
        )
        if len(g["slip_ids"]) > 1:
            duplicate_groups.append({
                "kind": "duplicate_slip_import",
                "code": CODE_DUPLICATE,
                "sample_id": sample.sample_id,
                "service_key": g["service"].service_key,
                "run_id": g["run_id"], "seq": g["seq"],
                "slip_ids": list(g["slip_ids"]),
                "detail": "同一次真实服务开始被重复导入为多张签条，只计一个来源样本",
            })
        if len(g["receipt_ids"]) > 1 or (len(g["receipt_ids"]) == 1 and g["claim_count"] > 1):
            duplicate_groups.append({
                "kind": "split_receipts_same_service",
                "code": CODE_DUPLICATE,
                "sample_id": sample.sample_id,
                "service_key": g["service"].service_key,
                "run_id": g["run_id"], "seq": g["seq"],
                "receipt_ids": list(g["receipt_ids"]),
                "detail": "一次长服务分出的多个回执仍算同一来源样本",
            })
        if len(categories_claimed) > 1:
            sample.qualification["_conflict"] = [{
                "legal": False,
                "reasons": [f"CATEGORY_CLAIM_CONFLICT:{categories_claimed}"],
                "checks": {},
            }]
        # 对每个相关指定类做资格检查
        for cat in cats:
            if cat["category"] not in g["categories"]:
                continue
            checks, reasons = qualify_service(
                g["service"], run_error=run.error,
                sample_reg_id=reg_id, course_reg_id=course_reg_id, cat=cat)
            sample.qualification[cat["category"]] = {"legal": checks["legal"],
                                                      "checks": checks, "reasons": reasons}
        samples.append(sample)

    # 声明解析失败的签条也留在证据里（计入阻断原因）
    claim_errors = [c for c in claims if c["error"]]

    # ---- 分类目核算独立样本 ----------------------------------------------
    category_results: dict[str, dict] = {}
    blockers: list[dict] = []
    for cat in cats:
        cname = cat["category"]
        cand = [s for s in samples if cname in s.qualification]
        legal = [s for s in cand if s.qualification[cname].get("legal")]
        legal.sort(key=lambda s: (s.run_id, s.service.seq))
        selected = legal[:cat["need"]]
        rejected_detail = []
        for s in cand:
            q = s.qualification[cname]
            if not q.get("legal"):
                rejected_detail.append({
                    "sample_id": s.sample_id,
                    "service_key": s.service.service_key,
                    "slip_ids": s.slip_ids,
                    "reasons": q.get("reasons", []),
                })
        result = {
            "category": cname,
            "required_level": cat["level"],
            "need": cat["need"],
            "min_continuous_us": cat["min_continuous_us"],
            "window": cat["window"],
            "legal_independent_samples": len(legal),
            "candidate_samples": len(cand),
            "selected_sample_ids": [s.sample_id for s in selected],
            "selected_service_keys": [s.service.service_key for s in selected],
            "shortfall": max(0, cat["need"] - len(legal)),
            "rejected": rejected_detail,
        }
        category_results[cname] = result
        if result["shortfall"] > 0:
            blockers.append({
                "code": CODE_BLOCKED,
                "category": cname,
                "detail": f"指定类 {cname!r} 需 {cat['need']} 份独立合法样本，"
                          f"回放核验后仅 {len(legal)} 份",
                "shortfall": result["shortfall"],
                "rejected": rejected_detail,
            })

    # ---- 课前预留拍审计（不可挪用、按回放核对）---------------------------
    reservation_audit = audit_reservations(manifest, bundle_dir, runs, samples, cats,
                                           course_reg_id)

    # 预留失败是审计事实：该预留拍不得计数/转类；若类目需求已由其他真实
    # 合格样本（在岗另核或授权补跑）兑现，不单独阻断解封。
    findings: list[dict] = []
    for a in reservation_audit:
        if not a["fulfilled"]:
            findings.append({
                "code": CODE_RESERVATION_LOST,
                "category": a["category"],
                "detail": f"预留拍 {a['reservation_id']}（类 {a['category']}）回放核对未兑现："
                          f"{'；'.join(a['reasons']) or '服务不存在'}；该拍不计数、不转类",
                "reservation_id": a["reservation_id"],
            })
    for d in duplicate_groups:
        findings.append({"code": CODE_DUPLICATE, "category": None,
                         "detail": d["detail"], "service_key": d["service_key"]})

    # ---- 延期/补跑授权链 --------------------------------------------------
    extension_audit = []
    run_auth = {str(rs.get("run_id")): rs.get("authorization")
                for rs in manifest.get("runs", []) or []}
    for ext in manifest.get("extensions", []) or []:
        if not isinstance(ext, dict):
            continue
        add_runs = ext.get("add_runs", []) or []
        missing = [r for r in add_runs if r not in runs]
        extension_audit.append({
            "id": ext.get("id", ""),
            "type": ext.get("type", "extension"),
            "approved_by": ext.get("approved_by", ""),
            "approved_at": ext.get("approved_at", ""),
            "reason": ext.get("reason", ""),
            "add_runs": add_runs,
            "missing_runs": missing,
            "signature_ok": verify_requirement_signature(ext),
            "run_authorizations": {r: run_auth.get(r) for r in add_runs},
        })
        if missing:
            sig_problems.append(f"延期/补跑授权 {ext.get('id')} 引用了不存在的 run {missing}")

    # 签名/清单级完整性问题
    for p in sig_problems:
        blockers.append({"code": CODE_SIGNATURE, "category": None, "detail": p})
    for c in claim_errors:
        blockers.append({
            "code": CODE_RUN_ERROR,
            "category": c["category"],
            "detail": f"签条 {c['slip_id']} -> {c['run_id']}: {c['error']}",
        })

    has_categories = bool(cats)
    unsealed = has_categories and not blockers and all(
        r["shortfall"] == 0 for r in category_results.values())
    if not has_categories:
        blockers.append({"code": CODE_NO_CATEGORY, "category": None,
                        "detail": "实验长未签署任何指定类要求，无法解封"})
        unsealed = False

    reason_codes = sorted({b["code"] for b in blockers})
    finding_codes = sorted({f["code"] for f in findings})
    verdict = {
        "schema": "fwstack/drill-verdict/v1",
        "verdict": CODE_OK if unsealed else CODE_BLOCKED,
        "unsealed": unsealed,
        "course_id": manifest.get("course_id", ""),
        "segment_id": manifest.get("segment_id", ""),
        "registration_id": course_reg_id,
        "generated_at": generated_at,
        "reason_codes": reason_codes,
        "finding_codes": finding_codes,
        "category_results": category_results,
        "blockers": blockers,
        "findings": findings,
        "duplicate_groups": duplicate_groups,
        "reservation_audit": reservation_audit,
        "statement": "全部样本由 fwstack 离线解释器按交付配置重新回放核验；"
                     "板未接触任何真实仪器。",
    }

    return CourseEvaluation(
        bundle_dir=bundle_dir, manifest=manifest, course_reg=course_reg,
        requirements=requirements, requirement_chain=chain,
        integrity_problems=sig_problems, runs=runs, claims=claims,
        samples=samples, duplicate_groups=duplicate_groups,
        reservation_audit=reservation_audit, extension_audit=extension_audit,
        category_results=category_results, verdict=verdict, generated_at=generated_at,
    )


def manifest_run_registration(manifest: dict, run_id: str) -> dict | None:
    for rs in manifest.get("runs", []) or []:
        if str(rs.get("run_id")) == run_id:
            return rs.get("registration")
    return None


def audit_reservations(manifest: dict, bundle_dir: str,
                       runs: dict[str, RunEvidence],
                       samples: list[Sample], cats: list[dict],
                       course_reg_id: str) -> list[dict]:
    cat_by_name = {c["category"]: c for c in cats}
    sample_by_key = {s.service.service_key: s for s in samples}
    audit: list[dict] = []
    seen_binding: dict[tuple[str, str], str] = {}
    for res in manifest.get("reservations", []) or []:
        if not isinstance(res, dict):
            continue
        rid = str(res.get("reservation_id", ""))
        cname = str(res.get("category", ""))
        run_id = str(res.get("run_id", ""))
        selector = res.get("service") or (
            {"seq": res["seq"]} if "seq" in res else None)
        entry = {
            "reservation_id": rid,
            "category": cname,
            "non_transferable": bool(res.get("non_transferable", True)),
            "run_id": run_id,
            "planned_window": res.get("planned_window"),
            "service_key": None,
            "fulfilled": False,
            "sample_id": None,
            "reasons": [],
            "note": res.get("note", ""),
        }
        cat = cat_by_name.get(cname)
        run = runs.get(run_id)
        if cat is None:
            entry["reasons"].append(f"预留类别 {cname!r} 不在生效要求中")
            audit.append(entry)
            continue
        if run is None:
            entry["reasons"].append(f"预留引用的 run {run_id!r} 未声明")
            audit.append(entry)
            continue
        if run.error:
            entry["reasons"].append(run.error)
            audit.append(entry)
            continue
        svc = resolve_service(run, selector)
        if svc is None:
            entry["reasons"].append("预留拍在回放中定位不到对应服务")
            audit.append(entry)
            continue
        entry["service_key"] = svc.service_key
        binding = (run_id, svc.seq)
        prev = seen_binding.get(binding)
        if prev and prev != cname:
            entry["reasons"].append(
                f"同一预留拍被同时保留给 {prev!r} 与 {cname!r}，预留不可挪用/转类")
        else:
            seen_binding[binding] = cname
        run_reg_data = manifest_run_registration(manifest, run_id)
        # 预留核对用的登记：run 自带登记覆盖，否则课程登记
        if run_reg_data:
            run_reg = registration_from_data(
                run_reg_data, bundle_dir,
                fallback_config=next((rs.get("config") for rs in manifest.get("runs", [])
                                      if str(rs.get("run_id")) == run_id), None))
            reg_id = run_reg.identity()
        else:
            reg_id = course_reg_id
        checks, reasons = qualify_service(
            svc, run_error=run.error, sample_reg_id=reg_id,
            course_reg_id=course_reg_id, cat=cat)
        entry["checks"] = checks
        entry["reasons"].extend(reasons)
        linked = sample_by_key.get(svc.service_key)
        if linked is not None:
            entry["sample_id"] = linked.sample_id
            linked.reservation_id = rid
        entry["fulfilled"] = not reasons
        audit.append(entry)
    return audit


# ---------------------------------------------------------------------------
# 封卷与发包回单
# ---------------------------------------------------------------------------

def _selected_registry(ev: CourseEvaluation) -> list[dict]:
    registry: list[dict] = []
    seq = 0
    for cname, result in ev.category_results.items():
        for sid in result["selected_sample_ids"]:
            s = next(x for x in ev.samples if x.sample_id == sid)
            seq += 1
            registry.append({
                "registry_seq": seq,
                "sample_id": s.sample_id,
                "category": cname,
                "reservation_id": s.reservation_id,
                "source_service_key": s.service.service_key,
                "run_id": s.run_id,
                "seq": s.service.seq,
                "slip_ids": s.slip_ids,
                "receipt_ids": s.receipt_ids,
                "registration_id": s.registration_id,
                "level": s.service.level,
                "arrival_us": s.service.arrival,
                "started_us": s.service.started,
                "finished_us": s.service.finished,
                "duration_us": s.service.duration_us,
                "longest_continuous_us": s.service.longest_continuous_us,
                "interruptions": [i.to_dict() for i in s.service.interruptions],
                "fact_digest": s.service.fact_digest,
            })
    return registry


def build_seal(ev: CourseEvaluation) -> dict:
    """把本轮全部回放证据、签条解析、核算与结论冻成封卷。"""
    registry = _selected_registry(ev)
    seal = {
        "schema": SCHEMA_SEAL,
        "seal_id": "",
        "sealed_at": ev.generated_at,
        "course": {
            "course_id": ev.manifest.get("course_id", ""),
            "title": ev.manifest.get("title", ""),
            "segment_id": ev.manifest.get("segment_id", ""),
        },
        "registration": ev.course_reg.to_dict(),
        "requirements_effective": ev.requirements,
        "requirement_digest": short_digest(ev.requirements, 16),
        "requirement_chain": ev.requirement_chain,
        "integrity_problems": ev.integrity_problems,
        "runs": [ev.runs[rid].to_evidence_dict()
                 for rid in sorted(ev.runs)],
        "slips": ev.manifest.get("slips", []) or [],
        "claim_resolution": ev.claims,
        "samples": [s.to_dict() for s in ev.samples],
        "duplicate_groups": ev.duplicate_groups,
        "reservations": ev.manifest.get("reservations", []) or [],
        "reservation_audit": ev.reservation_audit,
        "extensions": ev.manifest.get("extensions", []) or [],
        "extension_audit": ev.extension_audit,
        "used_sample_registry": registry,
        "verdict": ev.verdict,
        "statement": "封卷事实全部来自 fwstack 离线回放；板未接触任何真实仪器；"
                     "同一长服务的多回执/重复签条不重复计数。",
    }
    seal["seal_id"] = "SEAL-" + short_digest(({
        "course": seal["course"],
        "registration_id": seal["registration"]["registration_id"],
        "requirement_digest": seal["requirement_digest"],
        "run_digests": {rid: ev.runs[rid].replay_digest for rid in sorted(ev.runs)},
        "sample_keys": [s.service.service_key for s in ev.samples],
    }), 16)
    seal["seal_digest"] = digest_obj({k: v for k, v in seal.items() if k != "seal_digest"})
    return seal


def build_receipt(ev: CourseEvaluation, seal: dict, file_hashes: list[dict]) -> dict:
    """教学包发包回单：把同一证明的关键摘要与证据索引固化到回单。"""
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "receipt_id": "",
        "package_id": f"PKG-{ev.manifest.get('course_id', 'COURSE')}-{seal['seal_id'][5:13]}",
        "issued_at": ev.generated_at,
        "course_id": ev.manifest.get("course_id", ""),
        "title": ev.manifest.get("title", ""),
        "segment_id": ev.manifest.get("segment_id", ""),
        "registration_id": ev.course_reg.identity(),
        "seal_id": seal["seal_id"],
        "seal_digest": seal["seal_digest"],
        "requirement_digest": seal["requirement_digest"],
        "verdict": "unsealed",
        "fulfillment": {
            cname: {
                "need": r["need"],
                "legal_independent_samples": r["legal_independent_samples"],
                "selected_service_keys": r["selected_service_keys"],
                "selected_sample_ids": r["selected_sample_ids"],
            }
            for cname, r in ev.category_results.items()
        },
        "used_sample_registry": seal["used_sample_registry"],
        "proof": {
            "digest_algorithm": "sha256",
            "sealed_roll_file": "sealed_roll.json",
            "sealed_roll_digest": seal["seal_digest"],
            "bundle_manifest": "../course.json",
            "evidence": [
                {
                    "run_id": rid,
                    "evidence_file": f"evidence/{rid}.replay.json",
                    "evidence_digest": ev.runs[rid].replay_digest,
                    "config": next((rs.get("config") for rs in ev.manifest.get("runs", [])
                                    if str(rs.get("run_id")) == rid), None),
                    "events": next((rs.get("events") for rs in ev.manifest.get("runs", [])
                                    if str(rs.get("run_id")) == rid), None),
                }
                for rid in sorted(ev.runs)
            ],
            "recheck": "python3 -m fwstack.drill verify-receipt receipt.json",
        },
        "package_files": file_hashes,
        "statement": "本回单证明的全部样本均由离线回放按交付配置复现；"
                      "板未接触任何真实仪器；相同证明可由 verify-receipt 从本回单重算查到。",
    }
    receipt["receipt_id"] = "RCPT-" + short_digest({
        "package_id": receipt["package_id"], "seal_id": seal["seal_id"],
        "seal_digest": seal["seal_digest"], "issued_at": receipt["issued_at"],
    }, 16)
    receipt["receipt_digest"] = digest_obj({k: v for k, v in receipt.items()
                                            if k != "receipt_digest"})
    return receipt


def _hash_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_course(bundle_dir: str, out_dir: str | None = None,
               now: str | None = None) -> dict:
    """一站式：读清单 -> 回放核验 -> 封卷 ->（兑现时）发教学包与回单。

    返回包含 evaluation/seal/receipt/路径与退出码建议的报告字典。
    """
    bundle_dir = os.path.abspath(bundle_dir)
    manifest_path = os.path.join(bundle_dir, "course.json")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    out_dir = os.path.abspath(out_dir or os.path.join(bundle_dir, "out"))
    ev = evaluate_bundle(manifest, bundle_dir, now=now)
    seal = build_seal(ev)

    os.makedirs(os.path.join(out_dir, "evidence"), exist_ok=True)
    seal_path = os.path.join(out_dir, "sealed_roll.json")
    with open(seal_path, "w", encoding="utf-8") as fh:
        json.dump(seal, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    verdict_path = os.path.join(out_dir, "verdict.json")
    with open(verdict_path, "w", encoding="utf-8") as fh:
        json.dump(ev.verdict, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    evidence_paths: dict[str, str] = {}
    for rid, run in ev.runs.items():
        ep = os.path.join(out_dir, "evidence", f"{rid}.replay.json")
        with open(ep, "w", encoding="utf-8") as fh:
            json.dump(run.to_evidence_dict(), fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        evidence_paths[rid] = ep

    receipt = None
    receipt_path = os.path.join(out_dir, "receipt.json")
    package_path = os.path.join(out_dir, "teaching_package.json")
    if ev.verdict["unsealed"]:
        file_hashes = []
        # 包内材料：课程清单 + 每个 run 的配置/事件 + 封卷 + 证据
        tracked = [manifest_path, seal_path, verdict_path] + list(evidence_paths.values())
        for rs in manifest.get("runs", []) or []:
            for key in ("config", "events"):
                ref = rs.get(key)
                if isinstance(ref, str):
                    p = bundle_path(bundle_dir, ref)
                    if os.path.isfile(p):
                        tracked.append(p)
        seen = set()
        for p in tracked:
            ap = os.path.abspath(p)
            if ap in seen or not os.path.isfile(ap):
                continue
            seen.add(ap)
            rel = os.path.relpath(ap, out_dir)
            file_hashes.append({"path": rel, "sha256": _hash_file(ap)})
        receipt = build_receipt(ev, seal, file_hashes)
        with open(receipt_path, "w", encoding="utf-8") as fh:
            json.dump(receipt, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        package = {
            "schema": "fwstack/drill-teaching-package/v1",
            "package_id": receipt["package_id"],
            "receipt_id": receipt["receipt_id"],
            "issued_at": receipt["issued_at"],
            "course_id": ev.manifest.get("course_id", ""),
            "segment_id": ev.manifest.get("segment_id", ""),
            "seal_id": seal["seal_id"],
            "receipt": "receipt.json",
            "sealed_roll": "sealed_roll.json",
            "verdict": "verdict.json",
            "materials": file_hashes,
            "usage": "python3 -m fwstack.drill verify-receipt receipt.json",
        }
        with open(package_path, "w", encoding="utf-8") as fh:
            json.dump(package, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        exit_code = 0
    else:
        # 不兑现组合：只留封卷与阻断结论，绝不发教学包/回单
        if os.path.exists(receipt_path):
            os.remove(receipt_path)
        if os.path.exists(package_path):
            os.remove(package_path)
        exit_code = 2

    return {
        "bundle_dir": bundle_dir,
        "out_dir": out_dir,
        "evaluation": ev,
        "seal": seal,
        "receipt": receipt,
        "paths": {
            "seal": seal_path, "verdict": verdict_path,
            "receipt": receipt_path if receipt else None,
            "package": package_path if receipt else None,
            "evidence": evidence_paths,
        },
        "exit_code": exit_code,
    }


# ---------------------------------------------------------------------------
# 回单核验：从回单重新回放，复算同一证明
# ---------------------------------------------------------------------------

def verify_receipt(receipt_path: str, bundle_dir: str | None = None) -> dict:
    receipt_path = os.path.abspath(receipt_path)
    receipt_dir = os.path.dirname(receipt_path)
    with open(receipt_path, "r", encoding="utf-8") as fh:
        receipt = json.load(fh)
    problems: list[str] = []
    checked: list[str] = []

    if receipt.get("schema") != SCHEMA_RECEIPT:
        raise DrillError(f"不是 fwstack 发包回单: {receipt.get('schema')!r}")
    expect_digest = receipt.get("receipt_digest")
    actual_digest = digest_obj({k: v for k, v in receipt.items() if k != "receipt_digest"})
    if expect_digest != actual_digest:
        problems.append("回单自身摘要不符（回单被改动或签名链断裂）")
    else:
        checked.append("receipt_digest")

    proof = receipt.get("proof", {})
    seal_file = os.path.join(receipt_dir, proof.get("sealed_roll_file", "sealed_roll.json"))
    if not os.path.isfile(seal_file):
        problems.append(f"找不到封卷 {seal_file}")
        return {"ok": False, "problems": problems, "checked": checked}
    with open(seal_file, "r", encoding="utf-8") as fh:
        seal = json.load(fh)
    if seal.get("seal_digest") != digest_obj({k: v for k, v in seal.items()
                                             if k != "seal_digest"}):
        problems.append("封卷摘要不符（封卷被改动）")
    else:
        checked.append("seal_digest")
    if seal.get("seal_digest") != receipt.get("seal_digest"):
        problems.append("回单绑定的封卷摘要与实际封卷不一致")

    # 定位课程清单目录
    if bundle_dir is None:
        manifest_rel = proof.get("bundle_manifest", "../course.json")
        candidate = os.path.abspath(os.path.join(receipt_dir, manifest_rel))
        bundle_dir = candidate if os.path.isfile(os.path.join(candidate, "course.json")) \
            else os.path.dirname(candidate)
    bundle_dir = os.path.abspath(bundle_dir)
    manifest_path = os.path.join(bundle_dir, "course.json")
    if not os.path.isfile(manifest_path):
        problems.append(f"找不到课程清单 {manifest_path}，无法重新回放")
        return {"ok": False, "problems": problems, "checked": checked}
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)

    # 重新执行回单证据索引中的每个 run，并比对回放摘要
    rerun = {rid: execute_run(
        next(rs for rs in manifest.get("runs", []) if str(rs.get("run_id")) == rid),
        bundle_dir)
        for rid in (e["run_id"] for e in proof.get("evidence", []))
        if any(str(rs.get("run_id")) == rid for rs in manifest.get("runs", []))
    }
    for e in proof.get("evidence", []):
        rid = e["run_id"]
        run = rerun.get(rid)
        if run is None:
            problems.append(f"回单证据 {rid} 在课程清单中找不到对应 run")
            continue
        if run.error:
            problems.append(f"重新回放 {rid} 失败: {run.error}")
            continue
        if run.replay_digest != e["evidence_digest"]:
            problems.append(f"run {rid} 重新回放摘要与回单证据不一致（来源已被更换）")
        else:
            checked.append(f"replay:{rid}")
        ev_file = os.path.join(receipt_dir, e.get("evidence_file", f"evidence/{rid}.replay.json"))
        if os.path.isfile(ev_file):
            with open(ev_file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            if saved.get("replay_digest") != run.replay_digest:
                problems.append(f"证据文件 evidence/{rid}.replay.json 与重新回放不符")
        # 回单登记样本的事实必须能在新回放中逐笔查到
        for reg in receipt.get("used_sample_registry", []):
            if reg["run_id"] != rid:
                continue
            svc = next((s for s in run.services if s.seq == reg["seq"]), None)
            if svc is None:
                problems.append(f"回单样本 {reg['sample_id']} 在重放 {rid} 中消失")
                continue
            for field_name, got, want in (
                ("started_us", svc.started, reg["started_us"]),
                ("finished_us", svc.finished, reg["finished_us"]),
                ("longest_continuous_us", svc.longest_continuous_us,
                 reg["longest_continuous_us"]),
                ("fact_digest", svc.fact_digest, reg["fact_digest"]),
            ):
                if got != want:
                    problems.append(
                        f"回单样本 {reg['sample_id']} 的 {field_name} 重放为 {got}，"
                        f"回单记载为 {want}")
            checked.append(f"sample:{reg['sample_id']}")

    # 兑现份数与结论一致
    for cname, ful in receipt.get("fulfillment", {}).items():
        if len(ful["selected_service_keys"]) != ful["need"]:
            problems.append(f"回单兑现 {cname} 份数不自洽")
    if receipt.get("verdict") != "unsealed":
        problems.append("回单结论不是 unsealed")

    return {"ok": not problems, "problems": problems, "checked": checked,
            "bundle_dir": bundle_dir}


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def _print_report(report: dict) -> None:
    ev: CourseEvaluation = report["evaluation"]
    v = ev.verdict
    print(f"课程 {ev.manifest.get('course_id')} / 带班段 {ev.manifest.get('segment_id')}")
    print(f"登记 {ev.course_reg.identity()}  "
          f"任务={ev.course_reg.task_id}  板={ev.course_reg.board_name}  "
          f"组件={','.join(ev.course_reg.board_components) or '—'}")
    print("=" * 78)
    for rid, run in ev.runs.items():
        if run.error:
            print(f"[run {rid}] ✗ {run.error}")
            continue
        print(f"[run {rid}] 配置 {run.config_ref} 事件 {run.events_ref or '(内联)'} "
              f"模式 {run.mode}：回放 ok={run.result.ok}，历时 {run.result.finished_at}us")
        for s in run.services:
            ints = ",".join(f"{i.level}@{i.started}-{i.finished}" for i in s.interruptions) or "无"
            print(f"    #{s.seq} {s.level:4s} 开始={s.started} 结束={s.finished} "
                  f"完成={s.completed} 最长连续段={s.longest_continuous_us}us "
                  f"打断=[{ints}] key={s.service_key}")
    print("-" * 78)
    for cname, r in ev.category_results.items():
        print(f"[指定类 {cname}] 需 {r['need']} 份（{r['required_level']}，"
              f"连续≥{r['min_continuous_us']}us，窗口 {r['window']}）"
              f" -> 合法独立样本 {r['legal_independent_samples']} 份，"
              f"选用 {len(r['selected_sample_ids'])} 份")
        for rej in r["rejected"]:
            print(f"    ✗ {rej['service_key']} 签条 {rej['slip_ids']}: "
                  f"{'；'.join(rej['reasons'])}")
    if ev.duplicate_groups:
        print("-" * 78)
        for d in ev.duplicate_groups:
            print(f"[去重] {d['kind']}：{d['service_key']} -> {d['detail']}")
    if ev.reservation_audit:
        print("-" * 78)
        for a in ev.reservation_audit:
            mark = "✓ 已核对兑现" if a["fulfilled"] else "✗ 预留未兑现"
            print(f"[预留 {a['reservation_id']}] 类 {a['category']} {a['run_id']} "
                  f"{a['service_key']} -> {mark}"
                  + (f"：{'；'.join(a['reasons'])}" if a["reasons"] else ""))
    print("=" * 78)
    if v.get("findings"):
        print("审计发现（已记入封卷/回单，不改变本轮份数核算）：")
        for f in v["findings"]:
            print(f"  ! [{f['code']}] {f['detail']}")
    if v["unsealed"]:
        print("结论：解封通过（UNSEALED）——本轮组合兑现，已发教学包与发包回单。")
        print(f"封卷 {report['paths']['seal']}")
        print(f"回单 {report['paths']['receipt']}")
        print("复核：python3 -m fwstack.drill verify-receipt "
              f"{report['paths']['receipt']}")
    else:
        print("结论：不予解封（BLOCKED）——封卷已固化，但不发教学包/回单。")
        for b in v["blockers"]:
            print(f"  ✗ [{b['code']}] {b['detail']}")
        print(f"封卷 {report['paths']['seal']}；结论 {report['paths']['verdict']}")
        print("合法补救：按授权延期或补真实回放跑，重跑本流水线；不得用旧/预计样本补签。")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fwstack.drill",
        description="采样课程演练封卷/解封：离线回放核实服务来源、打断、完成与窗口")
    sub = p.add_subparsers(dest="cmd", required=True)

    run_help = "核验一个课程清单目录并封卷；兑现则发教学包回单（seal/unseal 为同义入口）"
    for cmd_name in ("run", "seal", "unseal"):
        pr = sub.add_parser(cmd_name, help=run_help if cmd_name == "run" else None)
        pr.add_argument("bundle", help="含 course.json 的课程清单目录")
        pr.add_argument("--out", help="产物目录（默认 <bundle>/out）")

    pv = sub.add_parser("verify-receipt", help="从发包回单重新回放并核对同一证明")
    pv.add_argument("receipt", help="receipt.json 路径")
    pv.add_argument("--bundle-dir", help="课程清单目录（默认按回单内相对路径推断）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd in ("run", "seal", "unseal"):
            report = run_course(args.bundle, out_dir=args.out)
            _print_report(report)
            return report["exit_code"]
        if args.cmd == "verify-receipt":
            check = verify_receipt(args.receipt, bundle_dir=args.bundle_dir)
            if check["ok"]:
                print(f"✓ 回单证明复核通过：{len(check['checked'])} 项核对一致")
                for item in check["checked"]:
                    print(f"  - {item}")
                return 0
            print("✗ 回单证明复核失败：", file=sys.stderr)
            for p in check["problems"]:
                print(f"  ✗ {p}", file=sys.stderr)
            return 2
    except DrillError as exc:
        print(f"演练核验无法处理: {exc}", file=sys.stderr)
        return 3
    return 1


if __name__ == "__main__":
    sys.exit(main())
