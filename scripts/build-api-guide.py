"""Build the published guide from its canonical Markdown. Requires requirements-dev."""
from pathlib import Path
import markdown
import json
import ast

ROOT=Path(__file__).resolve().parents[1]

def render():
    source=(ROOT/'docs/OPEN_API_GUIDE.md').read_text(encoding='utf-8')
    body=markdown.markdown(source,extensions=['tables','fenced_code','toc'],output_format='html')
    return '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>开放 API 接入文档 · 华军软件园</title><link rel="icon" href="huajun.ico"><link rel="stylesheet" href="api-guide.css"></head><body><nav><a href="../#apiconsole">返回开放 API 管控</a> · <a href="../docs">Swagger</a> · <a href="../openapi.json">OpenAPI JSON</a> · <a href="api-guide.md" download>下载 Markdown</a></nav><main>'+body+'</main></body></html>\n'

if __name__=='__main__':
    manifest=json.loads((ROOT/'app/business_operations.json').read_text(encoding='utf-8'))
    tree=ast.parse((ROOT/'app/business_api.py').read_text(encoding='utf-8'))
    groups=next(ast.literal_eval(node.value) for node in tree.body if isinstance(node,ast.Assign)
                and any(isinstance(target,ast.Name) and target.id=='GROUP_NAMES' for target in node.targets))
    (ROOT/'app/static/api-business-manifest.json').write_text(json.dumps([{**row,'group_name':groups[row['group']]} for row in manifest],ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    rows=['# 全部业务 API 操作索引','',
          '该索引中的路径相对于 Base URL；本机 Base URL 为 http://127.0.0.1:8000/soft，正式 Base URL 为 https://radar.ydsdoa.cn/soft。请求字段、响应模型和文件格式以运行实例的 /soft/openapi.json 为准。最低 scope 还须与创建者当前角色、工作区及资源状态同时满足。',
          '', '| 业务组 | 方法 | 开放路径 | 最低 Key 权限 | 操作 |','| --- | --- | --- | --- | --- |']
    rows.extend('| '+ ' | '.join([groups[r['group']],r['method'],r['path'],r['scope'],r['name']])+' |' for r in manifest)
    (ROOT/'docs/BUSINESS_API_OPERATIONS.md').write_text('\n'.join(rows)+'\n',encoding='utf-8')
    (ROOT/'app/static/api-business-operations.md').write_bytes((ROOT/'docs/BUSINESS_API_OPERATIONS.md').read_bytes())
    (ROOT/'app/static/api-guide.html').write_text(render(),encoding='utf-8')
    (ROOT/'app/static/api-guide.md').write_bytes((ROOT/'docs/OPEN_API_GUIDE.md').read_bytes())
    (ROOT/'app/static/api-extended-reference.md').write_bytes((ROOT/'docs/EXTERNAL_API.md').read_bytes())
    (ROOT/'app/static/yingyongbao-api.md').write_bytes((ROOT/'docs/YINGYONGBAO_API_CLIENT.md').read_bytes())
    (ROOT/'app/static/YINGYONGBAO_PAGE_TYPES_DEPLOY.md').write_bytes((ROOT/'docs/YINGYONGBAO_PAGE_TYPES_DEPLOY.md').read_bytes())
    print('Published api-guide.html and api-guide.md')
