"""
演示「拆分成任务执行」的规划环节（无需真实模型）。

用一个桩 call_llm 返回一段“像模型那样”的文本（含 ```json 围栏 + 前后解释），
验证 tasks.plan_tasks 的健壮解析与字段归一化，以及降级为单任务的逻辑。
"""
from __future__ import annotations

from app.tasks import (
    _extract_json_array,
    _normalize_task,
    plan_tasks,
    resolve_task_groups,
)


def check(name: str, got, want) -> None:
    """断言并打印，便于肉眼复核每一条模型输出形态。"""
    assert got == want, f"{name}：期望 {want}，实际 {got}"
    print(f"  ✓ {name} -> {got}")


def stub_call_llm(messages, config=None, temperature=None, max_tokens=None):
    """模拟模型：返回带围栏 + 解释文字的任务 JSON 数组。"""
    return (
        "好的，我把这个需求拆成 3 个子任务：\n\n"
        "```json\n"
        '[\n'
        '  {"title": "调研现有方案", "instruction": "搜索并整理当前行业内已有的类似解决方案，列出优缺点。"},\n'
        '  {"name": "设计系统架构", "desc": "基于调研结果，给出模块划分与数据流设计。"},\n'
        '  {"任务": "编写核心模块", "步骤内容": "实现上述架构中的核心业务逻辑并补充单元测试。"}\n'
        "]\n"
        "```\n\n以上即为执行计划。"
    )


def test_extract_and_normalize():
    print("== 1) JSON 抽取 + 字段归一化 ==")
    raw = stub_call_llm([])
    arr = _extract_json_array(raw)
    assert arr is not None, "应成功抽取 JSON 数组"
    normalized = [_normalize_task(x) for x in arr]
    for t in normalized:
        assert t and "title" in t and "instruction" in t, f"归一化失败：{t}"
    print("抽取到的原始条目数：", len(arr))
    for t in normalized:
        print("  -", t["title"], "=>", t["instruction"][:18], "…")


def test_plan_tasks():
    print("\n== 2) plan_tasks（含上下文对话）==")
    conversation = [
        {"role": "user", "content": "我想做一个本地知识库问答系统。"},
        {"role": "assistant", "content": "好的，我先了解一下你的技术栈。"},
    ]
    tasks = plan_tasks(
        "帮我从零搭建一个支持 Markdown 的本地知识库，并能用本地大模型问答。",
        call_llm=stub_call_llm,
        conversation=conversation,
    )
    assert 1 <= len(tasks) <= 8, "任务数量应在 1~8"
    for i, t in enumerate(tasks, 1):
        print(f"  任务{i}: [{t['title']}] {t['instruction'][:24]}…")
    assert tasks[1]["title"] == "设计系统架构", "name/desc 应被归一化为 title/instruction"
    assert tasks[2]["title"] == "编写核心模块", "中文键也应被识别"


def test_fallback():
    print("\n== 3) 模型未返回有效 JSON 时降级为单任务 ==")
    def bad_llm(*a, **k):
        return "抱歉我无法拆解，请直接执行。"
    tasks = plan_tasks("随便写个 hello world", call_llm=bad_llm)
    assert len(tasks) == 1, "应降级为单个任务"
    assert tasks[0]["instruction"] == "随便写个 hello world"
    print("  降级任务：", tasks[0])


def test_groups():
    """验证「执行批次 group」解析：决定前端流程图是串链还是并行分支。"""
    print("\n== 4) 执行批次（串行 / 并行）解析 ==")

    # 最关键的兜底：模型没给任何 group / 依赖 → 必须全部串行，绝不能塌陷成一批并行
    check("无任何提示 → 全串行",
          resolve_task_groups([{"title": "A"}, {"title": "B"}, {"title": "C"}]), [1, 2, 3])

    # 部分条目漏标 group：未标注的必须各自独立成一批
    check("部分未标注 → 不塌陷",
          resolve_task_groups([{"group": 1}, {}, {}, {"group": 2}]), [1, 2, 3, 4])

    check("标准 group 1,1,2 → 压成连续批次",
          resolve_task_groups([{"group": 1}, {"group": 1}, {"group": 2}]), [1, 1, 2])

    check("group 乱序给出 → 按数值重排",
          resolve_task_groups([{"group": 2}, {"group": 1}]), [2, 1])

    check("中文批次键 / 字符串数字",
          resolve_task_groups([{"批次": "第1批"}, {"批次": "第1批"}, {"批次": "第2批"}]), [1, 1, 2])

    # depends_on：模型用序号或标题表达依赖
    check("依赖-按序号",
          resolve_task_groups([{"title": "A"},
                               {"title": "B", "depends_on": [1]},
                               {"title": "C", "depends_on": [1, 2]}]), [1, 2, 3])

    check("依赖-按标题",
          resolve_task_groups([{"title": "收集材料"},
                               {"title": "写报告", "depends_on": ["收集材料"]}]), [1, 2])

    check("依赖-全无依赖 → 同批可并行",
          resolve_task_groups([{"title": "A", "depends_on": []},
                               {"title": "B", "depends_on": []},
                               {"title": "C", "depends_on": []}]), [1, 1, 1])

    # 成环必须降级为串行，绝不能死循环或崩掉
    check("依赖成环 → 降级串行",
          resolve_task_groups([{"title": "A", "depends_on": [2]},
                               {"title": "B", "depends_on": [1]}]), [1, 2])

    # 端到端：并行批次会被排到相邻位置，group 相同
    print("  -- plan_tasks 端到端（并行批次排序）--")
    def stub_parallel(messages, config=None, temperature=None, max_tokens=None):
        return ('[{"title": "查资料", "instruction": "i1", "group": 1},'
                ' {"title": "拟大纲", "instruction": "i2", "group": 2},'
                ' {"title": "查案例", "instruction": "i3", "group": 1}]')
    tasks = plan_tasks("做调研并写报告", call_llm=stub_parallel)
    check("按批次稳定排序（顺序）", [t["title"] for t in tasks], ["查资料", "查案例", "拟大纲"])
    check("按批次稳定排序（批次）", [t["group"] for t in tasks], [1, 1, 2])


if __name__ == "__main__":
    test_extract_and_normalize()
    test_plan_tasks()
    test_fallback()
    test_groups()
    print("\n✅ 全部通过")
