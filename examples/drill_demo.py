#!/usr/bin/env python3
"""采样课程演练 · 封卷/解封一条链端到端核验演示（全程离线、仅标准库）。

运行：
    python3 examples/drill_demo.py

它用 examples/course/bundles/ 下的 12 个课程清单逐条跑
``fwstack.drill`` 流水线（重新离线回放 -> 服务切分 -> 登记核对 ->
独立性去重 -> 要求核算 -> 封卷 -> 回单 -> 回单复核），并对任务书点名的
全部情形做断言：

  * 标准课：两份低级样本各有恰好 600us 无打断完整服务、两次真实低级开始、
    服务卷同在 [0,1500] 获准窗口 -> 解封；
  * 反例 A：其中一笔换成被 high 断开的低级真实回放（最长连续段 500us）
    -> 只余一份合法 -> 不解封；
  * 反例 B：两份完整回放不变，窗口尾端改到第二笔完成(1400)之前(1300)
    -> 不解封；
  * 反例 C：一份 600us 长服务被重复导入为两张签条 -> 去重后仅一个来源
    样本 -> 不解封；
  * 评估课②：课前预留拍被必须兑现的高优先事项占用 -> 预留核对失败、
    不转类；并演示在岗样本另核合格 / 授权补实跑两条合法补救；
  * 评估课③：现场加类 high -> 只认本轮回放的高级样本，旧 low 不能补签；
  * 开班问题：板端换过前台班，旧两张已验证样本能否解封——
    同一登记（任务+板组件+指纹不变）可以；登记被现场更换则不可以，
    须在新登记下重新真实跑。

任何断言失败都会以退出码 1 结束，评估人可直接据输出/产物核验。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from fwstack.deliver import fingerprint  # noqa: E402
from fwstack.drill import digest_obj, run_course, verify_receipt  # noqa: E402

BUNDLES = os.path.join(HERE, "course", "bundles")
SOURCES = os.path.join(HERE, "course", "sources")
CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


def load_json(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def run(name: str) -> dict:
    print("\n" + "#" * 84)
    print(f"# 场景 bundle/{name}")
    print("#" * 84)
    report = run_course(os.path.join(BUNDLES, name))
    v = report["evaluation"].verdict
    print(f"  结论: {v['verdict']}  unsealed={v['unsealed']}  "
          f"blockers={[b['code'] for b in v['blockers']]}  "
          f"findings={v.get('finding_codes')}")
    return report


def sample_by_key(report: dict, key: str):
    for s in report["evaluation"].samples:
        if s.service.service_key == key:
            return s
    return None


def main() -> int:
    if not os.path.isdir(BUNDLES):
        print("缺少 examples/course/bundles；请先运行 python3 examples/course/make_fixtures.py")
        return 3

    # ---- 1) 标准课：全部可成条件，解封 ------------------------------------
    r = run("standard")
    ev = r["evaluation"]
    v = ev.verdict
    cr = ev.category_results["low"]
    check("标准课解封", v["unsealed"], str(v["blockers"]))
    check("标准课 low 需2且合法2", cr["need"] == 2 and cr["legal_independent_samples"] == 2,
          f"need={cr['need']} legal={cr['legal_independent_samples']}")
    check("标准课选用两次不同开始", cr["selected_service_keys"] ==
          ["main_two_low#0", "main_two_low#1"], str(cr["selected_service_keys"]))
    s0 = sample_by_key(r, "main_two_low#0")
    s1 = sample_by_key(r, "main_two_low#1")
    check("第一笔完整600us且无打断", s0 and s0.service.longest_continuous_us == 600
          and not s0.service.interruptions and s0.service.completed,
          f"longest={s0.service.longest_continuous_us if s0 else '?'}")
    check("第二笔完整600us且无打断", s1 and s1.service.longest_continuous_us == 600
          and not s1.service.interruptions and s1.service.completed)
    check("两笔服务卷同在获准窗口[0,1500]",
          s0.service.finished <= 1500 and s1.service.finished <= 1500
          and s0.service.started >= 0 and s1.service.started >= 0)
    chk = verify_receipt(r["paths"]["receipt"], bundle_dir=os.path.join(BUNDLES, "standard"))
    check("标准课发包回单可重放复核", chk["ok"], str(chk["problems"]))
    check("标准课已出具回单文件", bool(r["paths"]["receipt"]) and os.path.isfile(r["paths"]["receipt"]))

    # ---- 2) 反例 A：一笔被 high 断开，只余一份合法 ------------------------
    r = run("interrupted")
    v = r["evaluation"].verdict
    cr = ev2 = r["evaluation"].category_results["low"]
    check("打断反例不解封", not v["unsealed"])
    check("打断反例仅1份合法", cr["legal_independent_samples"] == 1,
          f"legal={cr['legal_independent_samples']}")
    bad = sample_by_key(r, "main_broken#1")
    good = sample_by_key(r, "main_broken#0")
    check("被换入的低级样本确被 high 打断",
          bad is not None and len(bad.service.interruptions) == 1
          and bad.service.interruptions[0].level == "high"
          and (bad.service.interruptions[0].started, bad.service.interruptions[0].finished) == (900, 1100),
          str([i.to_dict() for i in bad.service.interruptions]) if bad else "missing")
    check("被打断样本最长连续段仅500us<600",
          bad and bad.service.longest_continuous_us == 500,
          f"longest={bad.service.longest_continuous_us if bad else '?'}")
    qbad = bad.qualification["low"]["reasons"] if bad else []
    check("资格原因含 INTERRUPTED:by=high 与连续性不足",
          any("SERVICE_INTERRUPTED:by=high" in x for x in qbad)
          and any("CONTINUOUS_SEGMENT_TOO_SHORT:longest=500" in x for x in qbad),
          str(qbad))
    check("未被打断的另一笔仍为合法600us",
          good and good.qualification["low"]["legal"]
          and good.service.longest_continuous_us == 600)
    check("阻断结论不落回单", r["paths"]["receipt"] is None)

    # ---- 3) 反例 B：窗口尾端改到第二笔完成之前 ----------------------------
    r = run("window_tail")
    v = r["evaluation"].verdict
    cr = r["evaluation"].category_results["low"]
    check("窗口反例不解封", not v["unsealed"])
    check("窗口反例仅1份合法", cr["legal_independent_samples"] == 1,
          f"legal={cr['legal_independent_samples']}")
    s2 = sample_by_key(r, "main_two_low#1")
    q = s2.qualification["low"]["reasons"]
    check("第二笔(完成1400)被窗口尾端1300拦下",
          any("WINDOW_OUT_OF_RANGE:finished=1400>end=1300" in x for x in q), str(q))
    s1 = sample_by_key(r, "main_two_low#0")
    check("第一笔(完成800)仍在窗口内合法", s1.qualification["low"]["legal"])

    # ---- 4) 反例 C：一份长服务重复导入两张签条 ----------------------------
    r = run("duplicate")
    v = r["evaluation"].verdict
    cr = r["evaluation"].category_results["low"]
    check("重复导入反例不解封", not v["unsealed"])
    check("去重后独立来源样本仅1份", cr["legal_independent_samples"] == 1,
          f"legal={cr['legal_independent_samples']}")
    dup = [d for d in v["duplicate_groups"] if d["kind"] == "duplicate_slip_import"]
    check("检出两张签条指向同一服务 long_one#0",
          len(dup) == 1 and dup[0]["slip_ids"] == ["SLIP-D1", "SLIP-D2"]
          and dup[0]["service_key"] == "long_one#0", str(v["duplicate_groups"]))
    only = [s for s in r["evaluation"].samples if s.service.service_key == "long_one#0"]
    check("两张签条合并为同一个样本", len(only) == 1 and only[0].slip_ids == ["SLIP-D1", "SLIP-D2"])
    check("重复导入记入审计发现", "DUPLICATE_SOURCE_SERVICE" in v.get("finding_codes", []))

    # ---- 5) 评估课②：预留被高优先事项占用（阻断）+ 两种补救 --------------
    r = run("reserved_occupied")
    v = r["evaluation"].verdict
    audits = {a["reservation_id"]: a for a in r["evaluation"].reservation_audit}
    check("预留占用课按原计划不解封", not v["unsealed"])
    check("RES-LOW-1 预留干净拍回放兑现",
          audits["RES-LOW-1"]["fulfilled"] and audits["RES-LOW-1"]["sample_id"])
    a2 = audits["RES-LOW-2"]
    check("RES-LOW-2 被高优先服务真实占用且核对失败",
          not a2["fulfilled"]
          and any("SERVICE_INTERRUPTED:by=high" in x for x in a2["reasons"])
          and any("longest=500" in x for x in a2["reasons"]), str(a2["reasons"]))
    check("预留失败列为审计发现而非转类计数",
          "RESERVED_BEAT_LOST" in v.get("finding_codes", [])
          and r["evaluation"].category_results["low"]["legal_independent_samples"] == 1)
    sel_ro = r["evaluation"].category_results["low"]["selected_service_keys"]
    check("预留拍不可挪用：被占失败拍不在选用清单，干净预留拍在列",
          "res_broken#0" not in sel_ro and "res_clean#0" in sel_ro, str(sel_ro))

    r = run("reserved_recovered")
    v = r["evaluation"].verdict
    check("在岗样本另核合格后解封", v["unsealed"], str(v["blockers"]))
    keys = r["evaluation"].category_results["low"]["selected_service_keys"]
    check("选用的是干净预留拍+在岗真实拍（非被占预留拍）",
          keys == ["on_duty_clean#0", "res_clean#0"], str(keys))
    check("被占预留仍保留失败审计",
          {a["reservation_id"]: a["fulfilled"] for a in r["evaluation"].reservation_audit}
          == {"RES-LOW-1": True, "RES-LOW-2": False})
    chk = verify_receipt(r["paths"]["receipt"], bundle_dir=os.path.join(BUNDLES, "reserved_recovered"))
    check("在岗补救课回单可复核", chk["ok"], str(chk["problems"]))

    r = run("reserved_remedied")
    v = r["evaluation"].verdict
    check("授权补实跑后解封", v["unsealed"], str(v["blockers"]))
    keys = r["evaluation"].category_results["low"]["selected_service_keys"]
    check("补跑 run supp_clean 被选用", "supp_clean#0" in keys and "res_clean#0" in keys, str(keys))
    ext = r["evaluation"].extension_audit[0]
    check("补跑带实验长授权链且签名自洽、run 挂钩",
          ext["id"] == "EXT-SUPP-1" and ext["signature_ok"] is True
          and ext["run_authorizations"].get("supp_clean") == {"extension": "EXT-SUPP-1"})
    chk = verify_receipt(r["paths"]["receipt"], bundle_dir=os.path.join(BUNDLES, "reserved_remedied"))
    check("补实跑课回单可复核", chk["ok"], str(chk["problems"]))

    # ---- 6) 评估课③：现场加类 -------------------------------------------
    r = run("added_category")
    v = r["evaluation"].verdict
    check("现场加类课兑现后解封", v["unsealed"], str(v["blockers"]))
    cr_l = r["evaluation"].category_results["low"]
    cr_h = r["evaluation"].category_results["high"]
    check("加类课 low 仍2份", cr_l["legal_independent_samples"] == 2)
    check("加类课 high 需1且本轮回放合法1份",
          cr_h["need"] == 1 and cr_h["legal_independent_samples"] == 1
          and cr_h["selected_service_keys"] == ["high_main#0"], str(cr_h))
    hi = sample_by_key(r, "high_main#0")
    check("高级服务真实完整200us无打断",
          hi and hi.service.longest_continuous_us == 200 and not hi.service.interruptions)
    chain = r["evaluation"].requirement_chain
    check("现场加类修正案已签署并入链",
          len(chain) == 1 and chain[0]["id"] == "AM-ADD-HIGH-1"
          and chain[0]["signature_ok"] is True and "high" in chain[0]["categories_after"])
    chk = verify_receipt(r["paths"]["receipt"], bundle_dir=os.path.join(BUNDLES, "added_category"))
    check("加类课回单可复核且含 high 兑现",
          chk["ok"] and r["receipt"]["fulfillment"]["high"]["need"] == 1, str(chk["problems"]))

    r = run("added_category_missing")
    v = r["evaluation"].verdict
    cr_h = r["evaluation"].category_results["high"]
    check("现场加类但无高级样本则不解封（旧low不能补签high）",
          not v["unsealed"] and cr_h["shortfall"] == 1
          and r["evaluation"].category_results["low"]["legal_independent_samples"] == 2)

    # ---- 7) 开班问题：换前台班，旧两张样本能否解封 ------------------------
    r = run("shift_same")
    ev = r["evaluation"]
    check("同一登记（换人不换登记）旧两样本可解封", ev.verdict["unsealed"], str(ev.verdict["blockers"]))
    old_samples = [s for s in ev.samples if s.run_id in ("old_a", "old_b")]
    check("两张旧样本登记与本次登记同一 registration_id",
          len(old_samples) == 2 and all(s.registration_id == ev.course_reg.identity()
                                        for s in old_samples),
          f"course={ev.course_reg.identity()} samples={[s.registration_id for s in old_samples]}")
    check("两次分别开始（独立回放、载荷相同）分别计",
          ev.category_results["low"]["selected_service_keys"] == ["old_a#0", "old_b#0"])
    chk = verify_receipt(r["paths"]["receipt"], bundle_dir=os.path.join(BUNDLES, "shift_same"))
    check("换班同登记课回单可复核", chk["ok"], str(chk["problems"]))

    r = run("shift_changed")
    ev = r["evaluation"]
    check("板组件登记被现场更换后旧样本不解封", not ev.verdict["unsealed"])
    old_samples = [s for s in ev.samples if s.run_id in ("old_a", "old_b")]
    check("旧样本回放本身真实合格（各600us）",
          all(s.service.longest_continuous_us == 600 and s.service.completed for s in old_samples))
    check("旧样本因登记不一致被拒",
          len(old_samples) == 2 and all(
              not s.qualification["low"]["legal"]
              and any("REGISTRATION_MISMATCH" in x for x in s.qualification["low"]["reasons"])
              for s in old_samples),
          str([s.qualification["low"]["reasons"] for s in old_samples]))
    check("新登记号确实不同于旧登记号",
          ev.course_reg.identity() != old_samples[0].registration_id)
    check("阻断时不发回单", r["paths"]["receipt"] is None)

    r = run("shift_recovered")
    ev = r["evaluation"]
    check("新登记下重新真实跑两笔后解封", ev.verdict["unsealed"], str(ev.verdict["blockers"]))
    new_samples = [s for s in ev.samples if s.run_id in ("new_a", "new_b")]
    with open(os.path.join(SOURCES, "course_board.fwboard"), encoding="utf-8") as fh:
        fp_old_board = fingerprint(fh.read())
    with open(os.path.join(SOURCES, "course_board_shift2.fwboard"), encoding="utf-8") as fh:
        fp_new_board = fingerprint(fh.read())
    check("新样本全部匹配新登记（含front_desk_io组件与新板指纹）",
          all(s.registration_id == ev.course_reg.identity() for s in new_samples)
          and "front_desk_io" in ev.course_reg.board_components
          and ev.course_reg.board_fingerprint == fp_new_board
          and fp_new_board != fp_old_board)

    # ---- 8) 回单防篡改：改记载但重算摘要仍被重放戳穿 ----------------------
    tmp = tempfile.mkdtemp(prefix="drill_tamper_")
    src_receipt = os.path.join(BUNDLES, "standard", "out", "receipt.json")
    shutil.copy(src_receipt, os.path.join(tmp, "receipt.json"))
    shutil.copy(os.path.join(BUNDLES, "standard", "out", "sealed_roll.json"),
                os.path.join(tmp, "sealed_roll.json"))
    shutil.copytree(os.path.join(BUNDLES, "standard", "out", "evidence"),
                    os.path.join(tmp, "evidence"))
    rp = os.path.join(tmp, "receipt.json")
    receipt = load_json(rp)
    receipt["used_sample_registry"][0]["finished_us"] = 9999
    receipt["receipt_digest"] = digest_obj(
        {k: v for k, v in receipt.items() if k != "receipt_digest"})
    with open(rp, "w", encoding="utf-8") as fh:
        json.dump(receipt, fh, ensure_ascii=False)
    chk = verify_receipt(rp, bundle_dir=os.path.join(BUNDLES, "standard"))
    check("篡改回单样本事实被重放复核发现", not chk["ok"]
          and any("重放为 800" in p for p in chk["problems"]), str(chk["problems"]))

    # ---- 9) CLI 入口冒烟：python -m fwstack.drill verify-receipt ----------
    proc = subprocess.run(
        [sys.executable, "-m", "fwstack.drill", "verify-receipt",
         os.path.join(BUNDLES, "standard", "out", "receipt.json")],
        cwd=ROOT, capture_output=True, text=True)
    check("CLI verify-receipt 退出码0", proc.returncode == 0 and "复核通过" in proc.stdout,
          proc.stderr[-300:])
    proc2 = subprocess.run(
        [sys.executable, "-m", "fwstack.cli", "drill", "run",
         os.path.join(BUNDLES, "duplicate"), "--out", os.path.join(tmp, "cli_dup")],
        cwd=ROOT, capture_output=True, text=True)
    check("CLI drill run 阻断场景退出码2", proc2.returncode == 2, proc2.stderr[-300:])

    # ---- 记分牌 -----------------------------------------------------------
    print("\n" + "=" * 84)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    print(f"核验项 {passed}/{len(CHECKS)} 通过")
    for name, detail in failed:
        print(f"  ✗ {name} {detail}")
    print("=" * 84)
    print("结论口径：换前台班不等于换登记；只有同一登记内真实、连续且达拍数的")
    print("服务样本可为该课段签认。标准课四条点名演示与三个评估课均已在上面核验。")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
