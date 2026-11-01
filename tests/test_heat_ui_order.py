"""回归：软件热度「立即查询」按钮必须先禁用再发请求。

POST /heat/run 会向百度凤巢提交一次全量查询；若按钮在请求返回前仍可点击，
快速双击会重复提交任务（审计 R1-F4）。此测试以源码契约方式固定
setLoading 与请求的先后顺序，以及失败路径恢复按钮的分支。
"""
from pathlib import Path


def _heat_run_source() -> str:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    start = js.index("async function triggerHeatRun(")
    end = js.index("/* ===== 定向监控版块", start)
    return js[start:end]


def test_heat_run_disables_button_before_request():
    body = _heat_run_source()
    disable = body.index("setLoading(btn, true)")
    request = body.index("api('/heat/run'")
    assert disable < request, "必须先 setLoading 禁用按钮，再发起 POST /heat/run"


def test_heat_run_reenables_button_when_start_fails():
    body = _heat_run_source()
    catch = body[body.index("catch (e)"):body.index("const started")]
    assert "setLoading(btn, false)" in catch, "启动失败时必须恢复按钮，避免永久停留在处理中"
