"""Build the published guide from its canonical Markdown. Requires requirements-dev."""
from pathlib import Path
import markdown

ROOT=Path(__file__).resolve().parents[1]

def render():
    source=(ROOT/'docs/OPEN_API_GUIDE.md').read_text(encoding='utf-8')
    body=markdown.markdown(source,extensions=['tables','fenced_code','toc'],output_format='html')
    return '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>开放 API 接入文档</title><link rel="stylesheet" href="/static/api-guide.css"></head><body><nav><a href="/#apiconsole">返回开放 API 管控</a> · <a href="/docs">Swagger</a> · <a href="/openapi.json">OpenAPI JSON</a> · <a href="/static/api-guide.md" download>下载 Markdown</a></nav><main>'+body+'</main></body></html>\n'

if __name__=='__main__':
    (ROOT/'app/static/api-guide.html').write_text(render(),encoding='utf-8')
    (ROOT/'app/static/api-guide.md').write_bytes((ROOT/'docs/OPEN_API_GUIDE.md').read_bytes())
    (ROOT/'app/static/api-extended-reference.md').write_bytes((ROOT/'docs/EXTERNAL_API.md').read_bytes())
    print('Published api-guide.html and api-guide.md')
