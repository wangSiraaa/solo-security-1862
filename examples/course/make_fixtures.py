#!/usr/bin/env python3
"""生成采样课程演练的全部课程清单与交付配置（确定性，可重复运行）。

产物：
  examples/course/bundles/<场景>/course.json   课程清单（登记/签署要求/run/签条/预留/修正案）
  examples/course/bundles/<场景>/config/*.json  由 fwstack 分析+交付生成的可回放配置

事件列在 examples/course/events/，课程固件/板卡在 examples/course/sources/。
评估人也可以直接 `python3 -m fwstack.drill run examples/course/bundles/standard`
核验这些已生成的清单；修改 sources 后重跑本脚本即可重建指纹绑定。
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from fwstack.analyzer import analyze
from fwstack.deliver import build_config, save_config
from fwstack.drill import sign_requirement
from fwstack.model import SHARED
from fwstack.parser import parse_board_file, parse_program_file

SRC = os.path.join(HERE, "sources")
EVENTS_REL = "../../events"
SOURCES_REL = "../../sources"
BUNDLES = os.path.join(HERE, "bundles")

COURSE_ID = "SAMPLING-DRILL-01"
SIGNER = "实验长·林岚"
SIGNED_AT = "2026-12-01T08:30:00+08:00"
COMPS = ["sim_mcu", "sim_adc", "sim_timer"]
COMPS_SHIFT2 = COMPS + ["front_desk_io"]

WINDOW_OK = {"start_us": 0, "end_us": 1500}
WINDOW_TAIL_EARLY = {"start_us": 0, "end_us": 1300}

LOW_REQ = {
    "category": "low",
    "need": 2,
    "level": "low",
    "min_continuous_us": 600,
    "require_uninterrupted": True,
    "forbid_interrupt_by": ["high"],
    "note": "两份低级样本：各有一段不少于600us且其间未被打断的完整低级服务",
}
HIGH_REQ_ADDED = {
    "category": "high",
    "need": 1,
    "level": "high",
    "min_continuous_us": 100,
    "require_uninterrupted": True,
    "forbid_interrupt_by": [],
    "note": "现场加类：一份完整高级优先服务（回放实测200us）",
}

_PROG = parse_program_file(os.path.join(SRC, "course_sampler.fw"))
_BOARD = parse_board_file(os.path.join(SRC, "course_board.fwboard"), "COURSE_NANO")
_BOARD_SHIFT2 = parse_board_file(os.path.join(SRC, "course_board_shift2.fwboard"),
                                 "COURSE_NANO")


def write_config(bundle: str, name: str, board=_BOARD, board_src: str = "course_board.fwboard") -> str:
    result = analyze(_PROG, board)
    if result.gaps:
        raise SystemExit(f"课程组合不应有缺口: {result.gaps}")
    cfg = build_config(result, SHARED)
    # 清单目录是 bundles/<场景>/，配置放在其 config/ 下；回放基址取清单目录，
    # 故配置内源路径相对清单目录写成 ../../sources/...
    cfg["program"]["path"] = f"{SOURCES_REL}/course_sampler.fw"
    cfg["board"]["path"] = f"{SOURCES_REL}/{board_src}"
    cfg_dir = os.path.join(BUNDLES, bundle, "config")
    os.makedirs(cfg_dir, exist_ok=True)
    path = os.path.join(cfg_dir, name)
    save_config(cfg, path)
    return f"config/{name}"


def signed_requirements(window=WINDOW_OK, categories=None, note="本轮实际解封要求") -> dict:
    req = {
        "signed_by": SIGNER,
        "signed_at": SIGNED_AT,
        "signing_note": note,
        "window": window,
        "categories": categories if categories is not None else [dict(LOW_REQ)],
        "used_sample_registry": [],
    }
    req["signature"] = sign_requirement(req, SIGNER)
    return req


def signed_amendment_add_high() -> dict:
    am = {
        "id": "AM-ADD-HIGH-1",
        "signed_by": SIGNER,
        "signed_at": "2026-12-01T10:15:00+08:00",
        "reason": "现场加类：演练临时新增高级指定类，旧的两份低级样本不能顶替",
        "add_categories": [dict(HIGH_REQ_ADDED)],
    }
    am["signature"] = sign_requirement(am)
    return am


def signed_extension_supp() -> dict:
    ext = {
        "id": "EXT-SUPP-1",
        "type": "supplementary_run",
        "signed_by": SIGNER,
        "approved_at": "2026-12-01T11:05:00+08:00",
        "reason": "课前预留的第二拍被必须兑现的高级优先服务占用且合法样本不足；"
                   "依法批准课后补一次真实低级服务回放，不用预计/旧样本补签",
        "add_runs": ["supp_clean"],
    }
    ext["signature"] = sign_requirement(ext)
    return ext


def registration(config_ref: str, components=None, segment_id="SHIFT-20261201-B（本次带班段）",
                 task_id="low-service-basic", task_name="低级采样完整服务认签") -> dict:
    return {
        "course_id": COURSE_ID,
        "segment_id": segment_id,
        "provided_by": "授课方·值班教师（给出带班段任务与板组件登记）",
        "task_id": task_id,
        "task_name": task_name,
        "board_name": "COURSE_NANO",
        "board_components": COMPS if components is None else components,
        "config": config_ref,
        "mode": "DRILL",
    }


def old_shift_registration(config_ref: str) -> dict:
    return registration(config_ref, components=list(COMPS),
                        segment_id="SHIFT-20261201-A（旧前台班，已验证）")


def write_bundle(name: str, manifest: dict) -> None:
    d = os.path.join(BUNDLES, name)
    os.makedirs(d, exist_ok=True)
    manifest["schema"] = "fwstack/drill-course/v1"
    manifest["course_id"] = COURSE_ID
    with open(os.path.join(d, "course.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(f"  bundle {name}/course.json")


def ev(fname: str) -> str:
    return f"{EVENTS_REL}/{fname}"


def build_all() -> None:
    print("生成课程演练 bundles ->", os.path.relpath(BUNDLES, ROOT))

    # 1) 标准课：两份完整低级服务（同一 run 内两次分别开始），同一获准窗口
    cfg_std = write_config("standard", "course.json")
    write_bundle("standard", {
        "title": "标准课：两份低级完整样本同窗口解封",
        "segment_id": "SHIFT-20261201-B（标准课）",
        "registration": registration(cfg_std),
        "requirements": signed_requirements(),
        "runs": [
            {"run_id": "main_two_low", "config": cfg_std, "events": ev("two_low.json"),
             "mode": "DRILL", "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "SLIP-L1", "category": "low", "run_id": "main_two_low",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-L2", "category": "low", "run_id": "main_two_low",
             "service": {"seq": 1}},
        ],
    })

    # 2) 换入被高优先级断开的低级样本：只余一份合法
    cfg_int = write_config("interrupted", "course.json")
    write_bundle("interrupted", {
        "title": "反例A：一笔低级样本被高优先级服务断开",
        "segment_id": "SHIFT-20261201-B（反例·打断）",
        "registration": registration(cfg_int),
        "requirements": signed_requirements(),
        "runs": [
            {"run_id": "main_broken", "config": cfg_int,
             "events": ev("interrupted_two.json"), "mode": "DRILL",
             "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "SLIP-L1", "category": "low", "run_id": "main_broken",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-L2", "category": "low", "run_id": "main_broken",
             "service": {"seq": 1}},
        ],
    })

    # 3) 窗口尾端改到第二笔完成之前
    cfg_win = write_config("window_tail", "course.json")
    write_bundle("window_tail", {
        "title": "反例B：允许窗口尾端早于第二笔完成",
        "segment_id": "SHIFT-20261201-B（反例·窗口）",
        "registration": registration(cfg_win),
        "requirements": signed_requirements(window=WINDOW_TAIL_EARLY,
                                           note="把允许窗口尾端改到第二笔完成(1400us)之前=1300us"),
        "runs": [
            {"run_id": "main_two_low", "config": cfg_win, "events": ev("two_low.json"),
             "mode": "DRILL", "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "SLIP-L1", "category": "low", "run_id": "main_two_low",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-L2", "category": "low", "run_id": "main_two_low",
             "service": {"seq": 1}},
        ],
    })

    # 4) 一份长服务被重复导入为两张签条
    cfg_dup = write_config("duplicate", "course.json")
    write_bundle("duplicate", {
        "title": "反例C：一份长服务重复导入为两张签条",
        "segment_id": "SHIFT-20261201-B（反例·重复导入）",
        "registration": registration(cfg_dup),
        "requirements": signed_requirements(),
        "runs": [
            {"run_id": "long_one", "config": cfg_dup, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "SLIP-D1", "category": "low", "run_id": "long_one",
             "service": {"seq": 0},
             "receipts": [{"receipt_id": "RCV-LONG-1"}]},
            {"slip_id": "SLIP-D2", "category": "low", "run_id": "long_one",
             "service": {"seq": 0},
             "receipts": [{"receipt_id": "RCV-LONG-2"}]},
        ],
    })

    # 5) 评估课之二：课前预留时段被必须兑现的更高优先事项占用（阻断）
    cfg_ro = write_config("reserved_occupied", "course.json")
    write_bundle("reserved_occupied", {
        "title": "评估课②：课前预留拍被高优先级事项占用（无在岗补核）",
        "segment_id": "SHIFT-20261201-B（预留被占用）",
        "registration": registration(cfg_ro),
        "requirements": signed_requirements(),
        "reservations": [
            {"reservation_id": "RES-LOW-1", "category": "low", "run_id": "res_clean",
             "service": {"seq": 0}, "planned_window": [0, 900],
             "non_transferable": True,
             "note": "课前为低级类保留的第一拍，不可挪用给其他类"},
            {"reservation_id": "RES-LOW-2", "category": "low", "run_id": "res_broken",
             "service": {"seq": 0}, "planned_window": [200, 1200],
             "non_transferable": True,
             "note": "课前预留的第二拍；该时段后来被必须兑现的高级优先服务真实占用"},
        ],
        "runs": [
            {"run_id": "res_clean", "config": cfg_ro, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": {"reservation": "RES-LOW-1"}},
            {"run_id": "res_broken", "config": cfg_ro, "events": ev("broken_one.json"),
             "mode": "DRILL", "authorization": {"reservation": "RES-LOW-2"}},
        ],
        "slips": [
            {"slip_id": "SLIP-R1", "category": "low", "run_id": "res_clean",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-R2", "category": "low", "run_id": "res_broken",
             "service": {"seq": 0}},
        ],
    })

    # 6) 预留被占用，但在岗另有真实合格样本（另核后兑现）
    cfg_rr = write_config("reserved_recovered", "course.json")
    write_bundle("reserved_recovered", {
        "title": "预留被占用后，在岗指定样本经回放另核合格",
        "segment_id": "SHIFT-20261201-B（预留占用·在岗补核）",
        "registration": registration(cfg_rr),
        "requirements": signed_requirements(),
        "reservations": [
            {"reservation_id": "RES-LOW-1", "category": "low", "run_id": "res_clean",
             "service": {"seq": 0}, "planned_window": [0, 900], "non_transferable": True},
            {"reservation_id": "RES-LOW-2", "category": "low", "run_id": "res_broken",
             "service": {"seq": 0}, "planned_window": [200, 1200], "non_transferable": True,
             "note": "被高级优先事项占用，预留失败且不得转给别人"},
        ],
        "runs": [
            {"run_id": "res_clean", "config": cfg_rr, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": {"reservation": "RES-LOW-1"}},
            {"run_id": "res_broken", "config": cfg_rr, "events": ev("broken_one.json"),
             "mode": "DRILL", "authorization": {"reservation": "RES-LOW-2"}},
            {"run_id": "on_duty_clean", "config": cfg_rr, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial",
             "note": "当班期间实际跑出的低级服务，未占用课前预留拍"},
        ],
        "slips": [
            {"slip_id": "SLIP-R1", "category": "low", "run_id": "res_clean",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-R2", "category": "low", "run_id": "res_broken",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-OD", "category": "low", "run_id": "on_duty_clean",
             "service": {"seq": 0}},
        ],
    })

    # 7) 预留失败后合法补实跑（带实验长延期/补跑授权）
    cfg_rm = write_config("reserved_remedied", "course.json")
    write_bundle("reserved_remedied", {
        "title": "预留被占用后经授权补一次真实回放，组合兑现",
        "segment_id": "SHIFT-20261201-B（补实跑补救）",
        "registration": registration(cfg_rm),
        "requirements": signed_requirements(),
        "reservations": [
            {"reservation_id": "RES-LOW-1", "category": "low", "run_id": "res_clean",
             "service": {"seq": 0}, "planned_window": [0, 900], "non_transferable": True},
            {"reservation_id": "RES-LOW-2", "category": "low", "run_id": "res_broken",
             "service": {"seq": 0}, "planned_window": [200, 1200], "non_transferable": True},
        ],
        "extensions": [signed_extension_supp()],
        "runs": [
            {"run_id": "res_clean", "config": cfg_rm, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": {"reservation": "RES-LOW-1"}},
            {"run_id": "res_broken", "config": cfg_rm, "events": ev("broken_one.json"),
             "mode": "DRILL", "authorization": {"reservation": "RES-LOW-2"}},
            {"run_id": "supp_clean", "config": cfg_rm, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": {"extension": "EXT-SUPP-1"}},
        ],
        "slips": [
            {"slip_id": "SLIP-R1", "category": "low", "run_id": "res_clean",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-R2", "category": "low", "run_id": "res_broken",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-S1", "category": "low", "run_id": "supp_clean",
             "service": {"seq": 0}},
        ],
    })

    # 8) 评估课之三：现场加类（加 high 一份，本轮真有高级回放）
    cfg_ac = write_config("added_category", "course.json")
    write_bundle("added_category", {
        "title": "评估课③：现场加指定类 high，本轮回放兑现",
        "segment_id": "SHIFT-20261201-B（现场加类）",
        "registration": registration(cfg_ac),
        "requirements": signed_requirements(),
        "amendments": [signed_amendment_add_high()],
        "runs": [
            {"run_id": "low_main", "config": cfg_ac, "events": ev("two_low.json"),
             "mode": "DRILL", "authorization": "initial"},
            {"run_id": "high_main", "config": cfg_ac, "events": ev("one_high.json"),
             "mode": "DRILL", "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "SLIP-L1", "category": "low", "run_id": "low_main",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-L2", "category": "low", "run_id": "low_main",
             "service": {"seq": 1}},
            {"slip_id": "SLIP-H1", "category": "high", "run_id": "high_main",
             "service": {"seq": 0}},
        ],
    })

    # 9) 现场加类但本轮没有该类真实服务（旧 low 不能补签 high）
    cfg_am = write_config("added_category_missing", "course.json")
    write_bundle("added_category_missing", {
        "title": "反例：现场加 high 但无高级样本",
        "segment_id": "SHIFT-20261201-B（加类无样本）",
        "registration": registration(cfg_am),
        "requirements": signed_requirements(),
        "amendments": [signed_amendment_add_high()],
        "runs": [
            {"run_id": "low_main", "config": cfg_am, "events": ev("two_low.json"),
             "mode": "DRILL", "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "SLIP-L1", "category": "low", "run_id": "low_main",
             "service": {"seq": 0}},
            {"slip_id": "SLIP-L2", "category": "low", "run_id": "low_main",
             "service": {"seq": 1}},
        ],
    })

    # 10) 板端换过前台班，但任务+板组件登记（含指纹）未变：两张旧样本可解封
    cfg_ss_cur = write_config("shift_same", "course.json")
    cfg_ss_old = write_config("shift_same", "course_old.json")
    write_bundle("shift_same", {
        "title": "换前台班·同一登记：旧两张已验证样本仍可解封",
        "segment_id": "SHIFT-20261201-B（新前台班）",
        "registration": registration(cfg_ss_cur),
        "requirements": signed_requirements(note="本次演练沿用同一任务与板组件登记"),
        "runs": [
            {"run_id": "old_a", "config": cfg_ss_old, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial",
             "registration": old_shift_registration(cfg_ss_old)},
            {"run_id": "old_b", "config": cfg_ss_old, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial",
             "registration": old_shift_registration(cfg_ss_old)},
        ],
        "slips": [
            {"slip_id": "OLD-SLIP-1", "category": "low", "run_id": "old_a",
             "service": {"seq": 0}, "verified_by": "旧前台班已验证"},
            {"slip_id": "OLD-SLIP-2", "category": "low", "run_id": "old_b",
             "service": {"seq": 0}, "verified_by": "旧前台班已验证"},
        ],
    })

    # 11) 换班后板组件登记被现场更换（新板源指纹+新组件）：旧样本不可用
    cfg_sc_old = write_config("shift_changed", "course_old.json", board=_BOARD,
                             board_src="course_board.fwboard")
    cfg_sc_new = write_config("shift_changed", "course_new.json", board=_BOARD_SHIFT2,
                             board_src="course_board_shift2.fwboard")
    write_bundle("shift_changed", {
        "title": "换前台班·板登记被更换：旧两张样本不能解封本次演练",
        "segment_id": "SHIFT-20261201-B（板组件重新登记）",
        "registration": registration(cfg_sc_new, components=COMPS_SHIFT2,
                                     task_name="低级采样完整服务认签（含front_desk_io登记）"),
        "requirements": signed_requirements(note="新登记要求；先验演示被现场更换，不得沿用旧样本"),
        "runs": [
            {"run_id": "old_a", "config": cfg_sc_old, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial",
             "registration": old_shift_registration(cfg_sc_old)},
            {"run_id": "old_b", "config": cfg_sc_old, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial",
             "registration": old_shift_registration(cfg_sc_old)},
        ],
        "slips": [
            {"slip_id": "OLD-SLIP-1", "category": "low", "run_id": "old_a",
             "service": {"seq": 0}, "verified_by": "旧前台班已验证"},
            {"slip_id": "OLD-SLIP-2", "category": "low", "run_id": "old_b",
             "service": {"seq": 0}, "verified_by": "旧前台班已验证"},
        ],
    })

    # 12) 登记更换后在新登记下重新真实跑两笔：可解封（合法补救）
    cfg_sr_new = write_config("shift_recovered", "course_new.json", board=_BOARD_SHIFT2,
                              board_src="course_board_shift2.fwboard")
    write_bundle("shift_recovered", {
        "title": "登记更换后按新登记补跑两笔真实低级服务：解封",
        "segment_id": "SHIFT-20261201-B（新登记补跑）",
        "registration": registration(cfg_sr_new, components=COMPS_SHIFT2,
                                     task_name="低级采样完整服务认签（含front_desk_io登记）"),
        "requirements": signed_requirements(),
        "runs": [
            {"run_id": "new_a", "config": cfg_sr_new, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial"},
            {"run_id": "new_b", "config": cfg_sr_new, "events": ev("one_low.json"),
             "mode": "DRILL", "authorization": "initial"},
        ],
        "slips": [
            {"slip_id": "NEW-SLIP-1", "category": "low", "run_id": "new_a",
             "service": {"seq": 0}},
            {"slip_id": "NEW-SLIP-2", "category": "low", "run_id": "new_b",
             "service": {"seq": 0}},
        ],
    })

    print("全部课程清单生成完毕。")


if __name__ == "__main__":
    build_all()
