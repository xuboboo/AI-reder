"""回归：软件动态翻页失败后的状态恢复契约。

点击「下一页」时 eventsOffset 先于请求推进；请求失败若不回滚，
页码标签停留在旧页、与实际 offset 失配，用户重试「下一页」会直接
跳过该页——且旧实现失败后「下一页」被永久禁用，整个翻页只能靠
上一页或刷新逃生（2026-11-02 用户报告的点下一页跳转逻辑不对）。
此测试以源码契约固定失败路径的回滚与双按钮恢复，以及确认更新后
必须停留在当前页。

2026-11-02 十轮独立审计扩展：审计日志 / API 调用日志 / 定向监控 /
监控库 / 任务中心五个同级分页器存在同类缺陷（失败后 offset 不回滚
导致重试跳页；library/tasks 还缺失失败提示）。这里统一钉住各分页
点击处理器的「先记 prev、失败回滚并 toast」契约。
"""
from pathlib import Path


def _load_events_source() -> str:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    start = js.index("async function loadEvents(")
    end = js.index("async function loadVersionCandidates(")
    return js[start:end]


def _ack_handler_source() -> str:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    # 锚定 querySelector 的处理器（首个 data-ack-event 出现在行模板里）
    start = js.index("'[data-ack-event]'")
    return js[start:start + 600]


def _handler_source(anchor: str, length: int = 400) -> str:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    start = js.index(anchor)
    return js[start:start + length]


# (处理器锚点, 推进表达式片段, 回滚表达式片段)；锚定 addEventListener 行，
# 避免 $('#audit-prev') 之类先命中 loader 内部的 .disabled 渲染行
PAGER_CASES = [
    ("$('#audit-prev').addEventListener", "auditOffset=Math.max(0,auditOffset-AUDIT_PAGE_SIZE)", "auditOffset=prev"),
    ("$('#audit-next').addEventListener", "auditOffset+=AUDIT_PAGE_SIZE", "auditOffset=prev"),
    ("$('#apilogs-prev').addEventListener", "state.apiLogsOffset=Math.max(0,state.apiLogsOffset-state.apiLogsLimit)", "state.apiLogsOffset=prev"),
    ("$('#apilogs-next').addEventListener", "state.apiLogsOffset+=state.apiLogsLimit", "state.apiLogsOffset=prev"),
    ("$('#library-prev').addEventListener", "state.libraryOffset=Math.max(0,state.libraryOffset-state.libraryLimit)", "state.libraryOffset=prev"),
    ("$('#library-next').addEventListener", "state.libraryOffset+=state.libraryLimit", "state.libraryOffset=prev"),
    ("$('#tasks-prev').addEventListener", "tasksOffset=Math.max(0,tasksOffset-TASKS_PAGE_SIZE)", "tasksOffset=prev"),
    ("$('#tasks-next').addEventListener", "tasksOffset+=TASKS_PAGE_SIZE", "tasksOffset=prev"),
    ("['tw-prev','twOffset',-50]", "state[key]=Math.max(0,state[key]+step)", "state[key]=prev"),
]


def test_events_load_success_records_last_good_page():
    body = _load_events_source()
    try_block = body[body.index("try {"):body.index("} catch (error) {")]
    assert "eventsLastGoodOffset = offset" in try_block, "成功加载必须记录当前页 offset，供失败回滚"
    assert "eventsLastGoodHasNext = rows.length > EVENTS_PAGE_SIZE" in try_block, "成功加载必须记录是否有下一页，供失败恢复按钮"


def test_events_load_failure_rolls_back_and_restores_buttons():
    body = _load_events_source()
    catch = body[body.index("} catch (error) {"):]
    assert "eventsOffset = eventsLastGoodOffset" in catch, "失败必须回滚 offset，否则页码标签与内容失真、重试会跳页"
    assert "'#events-page'" in catch, "失败必须重算页码标签"
    assert "'#events-next'" in catch and "disabled" in catch, "失败必须恢复「下一页」按钮，不能永久禁用"
    assert "'#events-prev'" in catch, "失败必须恢复「上一页」按钮"
    assert catch.index("eventsOffset = eventsLastGoodOffset") < catch.index("'#events-page'"), "必须先回滚 offset 再渲染页码"


def test_events_reset_zeroes_last_good_page():
    """筛选/刷新/搜索从第 1 页重来；失败回滚目标必须同步归零，
    否则会回滚到旧筛选窗口的页码（页码标签出现垃圾值）。"""
    body = _load_events_source()
    reset = body[body.index("if (keepPage !== true) {"):body.index("const request = ++eventsRequest;")]
    assert "eventsOffset = 0" in reset
    assert "eventsLastGoodOffset = 0" in reset, "重置加载必须同步归零回滚锚点"
    assert "eventsLastGoodHasNext = true" in reset, "重置后对新筛选集一无所知，下一页应可探测"


def test_events_ack_keeps_current_page():
    ack = _ack_handler_source()
    assert "loadEvents(true)" in ack, "确认更新后必须停留在当前页，不能跳回第 1 页"


def test_events_failure_notifies_user():
    body = _load_events_source()
    catch = body[body.index("} catch (error) {"):]
    assert "toast(" in catch, "loadEvents 自吞错误，失败必须自行 toast 提示，不能只有表格错误行"


def test_sibling_pagers_rollback_on_failure():
    for anchor, advance, rollback in PAGER_CASES:
        handler = _handler_source(anchor)
        assert advance in handler, f"{anchor} 缺少翻页推进表达式"
        assert rollback in handler, f"{anchor} 失败后必须回滚 offset 到点击前的页，否则重试会跳页"
        assert handler.index(rollback) < handler.index("toast("), f"{anchor} 回滚必须与失败提示同处 catch 内"
        assert "toast(" in handler, f"{anchor} 失败必须有 toast 提示"
