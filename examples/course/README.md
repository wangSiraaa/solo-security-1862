# 采样课程演练 · 封卷/解封核验链（fwstack.drill）

这是建在 `fwstack` 离线解释器之上的**采样课程演练签认层**。它回答一个问题：
演练封卷里的每一张样本签条，究竟来自**哪一次模拟服务**的哪一次真实开始？
所有结论都由离线回放重新核验，**板未接触任何真实仪器**。

> 开班问题：「板端换过前台班，之前两张已验证样本还能拿来解封这次演练吗？」
> 规则不是看换没换人，而是看**同一登记**：授课方给出的带班段任务 + 板组件
> 登记（绑定交付配置里的程序/板卡指纹、模式、栈接法）。
> - 换人、换带班段编号，但任务与板组件登记（含源文件指纹、组件清单）不变
>   → 旧两张样本经重新回放仍可签认（见 `bundles/shift_same`，解封）；
> - 板组件登记被现场更换（换板源/加保留区/重登记组件、程序被现场替换）
>   → 旧样本回放再真实也属于**另一个登记**，不能为新段签认
>   （见 `bundles/shift_changed`，阻断）；须在新登记下重新真实跑
>   （见 `bundles/shift_recovered`，解封）。

## 一条命令核验全部点名情形

```bash
# 58 项断言的端到端记分牌（标准课 + 三个评估课 + 四个点名反例 + 回单防篡改）
python3 examples/drill_demo.py

# 或单独核验某个课程清单（退出码 0=解封，2=核验不通过，3=清单/回单无法处理）
python3 -m fwstack.drill run examples/course/bundles/standard
python3 -m fwstack.drill verify-receipt \
    examples/course/bundles/standard/out/receipt.json

# 也挂在主 CLI 下：python3 -m fwstack.cli drill run <bundle>
# 重建本目录的配置与课程清单（改了 sources/ 后运行）
python3 examples/course/make_fixtures.py

# 单元测试（含 tests/test_drill.py 20 项）
python3 -m unittest discover -s tests
```

`run <bundle>` 始终先**重新回放**清单引用的每个 run（不采信任何导入的声称
记录），然后在 `<bundle>/out/` 写出：

| 产物 | 内容 |
|---|---|
| `sealed_roll.json` | 封卷：登记、签署要求与修正案链、每个 run 的回放记录/审计轨迹/服务切分、签条解析、样本资格、去重组、预留审计、结论、已用样本登记、封卷摘要 |
| `verdict.json` | 解封结论：各类需几份/合法几份/选用哪些来源服务、blockers（硬阻断）与 findings（审计发现）、原因码 |
| `evidence/<run_id>.replay.json` | 每个 run 的可复核回放证据（EventRecord + 解释器轨迹 + 服务切分 + 摘要） |
| `receipt.json` | **发包回单**：仅在整组要求兑现时出具；内嵌证明摘要、已用样本登记、证据摘要与文件哈希 |
| `teaching_package.json` | 教学包清单与回单索引（同样仅兑现时生成） |

阻断时只留封卷与结论，**不发回单/教学包**；重跑会清掉旧回单。
`verify-receipt` 会从回单重新定位课程清单、重跑全部回放、逐笔比对
开始/结束/最长连续段/事实摘要与封卷摘要、回单自身摘要——篡改任一记载
都会被戳穿（演示含伪造摘要的篡改用例）。

## 核验规则（与任务书逐条对应）

1. **回放取证**：每张签条指向一个 `run`（交付配置 + 事件列 + 模式）。
   引擎调用 `fwstack.interpreter.replay` 真实回放，从 EventRecord 区间的
   嵌套包含关系核实每个服务的**开始、结束、是否完成（served）、被哪一类
   更高优先级服务打断**（如 high `[900,1100]` 嵌套在 low `[800,1600]`
   内），并扣掉打断区间算出**最长未打断连续段**。
2. **同一登记**：登记身份 `REG-<sha256 前16位>` 由任务、板名、板组件清单、
   模式、栈接法与程序/板卡指纹共同决定（人员/段号是元数据，不入身份）。
   样本登记号与本次课程登记号不一致即 `REGISTRATION_MISMATCH`。配置源指纹
   在回放时再由 `verify_fingerprints` 核一遍；源被现场更换 → 回放直接被拒。
3. **独立性以“一次真实服务开始”为键**（`run_id#seq`）：
   - 同一长服务拆出的多个回执、或同一服务被重复导入成多张签条 → 合并为
     **一个**来源样本（`duplicate_groups` 留痕）；
   - 两次分别开始（同一 run 内两个事件，或两个独立 run，哪怕事件载荷完全
     相同、时间戳同构）→ 分别计为独立样本。
4. **实验长签署的实际要求** `requirements`（带 `signature` 离线签名）按
   指定类给出：`need` 份独立样本、`level` 映射回放等级、
   `min_continuous_us`（标准课 low=600）、`require_uninterrupted`、
   `forbid_interrupt_by`、`window {start_us,end_us}`（服务整个区间
   `started>=start` 且 `finished<=end` 才在窗内；标准课两笔同在
   `[0,1500]`）。现场加类/改窗用带签名的 `amendments` 顺序合并，旧类样本
   不能顶替新加类。
5. **两种选样方式都支持**：
   - *课前预留*：`reservations[]` 为各类保留 `non_transferable` 独立拍，
     绑定 run/服务；结束后按回放核对，失败原因精确到打断/连续段；预留拍
     不能转给其他类，被高优先事项占用即该预留失败；当班其他真实样本仍可
     经同一套资格检查另核（`reserved_recovered`）。
   - *回放后选取*：不固定课前拍，全部回放后按类确定性选取合法独立样本
     （`standard`/`added_category`/`shift_*` 即此模式，占用少）。
   - 发现断续/不足：只能凭 `extensions[]`（实验长/授课方授权的延期或
     `supplementary_run` 补实跑，带签名与 `add_runs` 挂钩）补真实回放后
     重跑（`reserved_remedied`）；系统不接受用旧样本或预计样本补签。
6. **兑现才发包**：所有指定类合法独立样本数 ≥ `need` 且无硬阻断才
   `UNSEALED` 并生成回单；预留失败、重复导入等作为 `findings` 留痕，
   但若份数已由其他真实合格样本兑现，不阻止解封（被占预留拍本身永不计数）。

## 课程清单 contract（`course.json`, schema `fwstack/drill-course/v1`）

```jsonc
{
  "schema": "fwstack/drill-course/v1",
  "course_id": "SAMPLING-DRILL-01",
  "title": "…",
  "segment_id": "…本次带班段…",
  "registration": {
    "provided_by": "授课方·…",
    "task_id": "low-service-basic", "task_name": "…",
    "board_name": "COURSE_NANO",
    "board_components": ["sim_mcu", "sim_adc", "sim_timer"],
    "config": "config/course.json",   // 相对清单目录的交付配置
    "mode": "DRILL"
  },
  "requirements": {                   // 实验长单独签署（signature 可选但建议）
    "signed_by": "实验长·林岚", "signed_at": "…",
    "window": {"start_us": 0, "end_us": 1500},
    "categories": [
      {"category": "low", "need": 2, "level": "low",
       "min_continuous_us": 600, "require_uninterrupted": true,
       "forbid_interrupt_by": ["high"]}
    ],
    "used_sample_registry": [],
    "signature": "SIG-…"
  },
  "amendments": [ /* 现场加类/改窗，带签名；add_categories 或 categories/window */ ],
  "reservations": [ /* 可选：课前不可挪用预留拍 */ ],
  "extensions": [ /* 可选：延期/补实跑授权 */ ],
  "runs": [
    {"run_id": "main_two_low", "config": "config/course.json",
     "events": "../../events/two_low.json",   // 也可内联事件列表
     "mode": "DRILL",
     "authorization": "initial",               // 或 {"reservation":"RES-…"} / {"extension":"EXT-…"}
     "registration": { /* 可选：旧登记样本自带的登记覆盖（换班场景） */ }}
  ],
  "slips": [
    {"slip_id": "SLIP-L1", "category": "low", "run_id": "main_two_low",
     "service": {"seq": 0},                    // 或 {"level":"low","started":200}
     "receipts": [ {"receipt_id": "RCV-1"} ]  // 长服务的拆分回执（同服务去重）
    }
  ]
}
```

路径解析：`config`/`events` 相对 `course.json` 所在目录；交付配置内部的
程序/板卡路径按“清单目录 → fwstack 仓库根 → cwd”顺序找回放基址，因此
本目录的配置写成 `../../sources/*.fw` 即可随包自包含回放。

## 场景对照表（评估人核验用）

| bundle | 课程性质 | 预期结论 | 核验要点 |
|---|---|---|---|
| `standard` | 标准课，条件全可成 | **解封** (exit 0) | 2 份 low 各 600us 无打断；两次开始 `#0[200,800]`、`#1[800,1400]`；同在窗口 `[0,1500]`；回单复核通过 |
| `interrupted` | 点名反例 A | 阻断 (2) | 第二笔被 high `[900,1100]` 打断，最长连续段 500<600；仅 1 份合法 |
| `window_tail` | 点名反例 B | 阻断 (2) | 窗口尾端 1300 < 第二笔完成 1400；`WINDOW_OUT_OF_RANGE` |
| `duplicate` | 点名反例 C | 阻断 (2) | 同一 `long_one#0` 被 SLIP-D1/D2 重复导入；去重后仅 1 个来源样本 |
| `reserved_occupied` | 评估课②：预留被高优先事项占用 | 阻断 (2) | RES-LOW-1 兑现；RES-LOW-2 被 high 打断失败并留痕；不转类；无回单 |
| `reserved_recovered` | 预留占用 + 在岗样本另核 | **解封** | 选用 `on_duty_clean#0`+`res_clean#0`；RES-LOW-2 失败审计保留 |
| `reserved_remedied` | 预留占用 + 授权补实跑 | **解封** | `EXT-SUPP-1` 签名授权挂钩 `supp_clean`；选用补跑样本 |
| `added_category` | 评估课③：现场加类 high | **解封** | 修正案 AM-ADD-HIGH-1 签署；2 low + 1 high(200us) 本轮回放兑现 |
| `added_category_missing` | 加类但无高级样本 | 阻断 (2) | high 缺 1；两份 low 合法也不能补签 high |
| `shift_same` | 换前台班、登记不变 | **解封** | 旧 run `old_a/old_b` 与本次同一 `REG-…`；同载荷两次开始分别计 |
| `shift_changed` | 换班且板登记被更换 | 阻断 (2) | 旧样本回放真实(600us)但 `REGISTRATION_MISMATCH`；新板指纹+`front_desk_io` 组件 |
| `shift_recovered` | 新登记下补跑 | **解封** | `new_a/new_b` 匹配新登记后兑现 |

## 配套文件

- `sources/course_sampler.fw`：演练固件。低级服务 `course_lo` 自身工作合计
  正好 600us（100+450+50），`lo_mid` 区间对 high 开放，可被真实嵌套打断；
  高级服务 `course_hi` 合计 200us。
- `sources/course_board.fwboard`：模拟板 `COURSE_NANO`（宽松窗口）。
- `sources/course_board_shift2.fwboard`：换班后重新登记的板（新增
  `front_desk_io` 保留区，源指纹不同）。
- `events/*.json`：五组确定性事件列（两低、单低、两低+一高打断、
  单低+高打断、单高）。
- `make_fixtures.py`：生成全部 bundle 的配置与带签名 `course.json`。
- `../drill_demo.py`：58 项断言的一条链演示。
- `../../fwstack/drill.py`：引擎 + CLI（`run` / `verify-receipt`）。
- `../../tests/test_drill.py`：20 项单元测试。
