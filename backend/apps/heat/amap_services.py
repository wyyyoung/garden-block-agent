"""High-level, server-side AMap Web API and Streamable HTTP MCP calls."""
import json
import os
from urllib.parse import urlencode

import requests


class AmapError(RuntimeError):
    pass


def _web_get(path, params):
    key = os.getenv('AMAP_WEBSERVICE_KEY', '').strip()
    if not key:
        raise AmapError('未配置高德 Web 服务 Key')
    try:
        response = requests.get('https://restapi.amap.com' + path, params={**params, 'key': key}, timeout=12)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AmapError('高德 Web 服务暂不可用') from exc
    if str(data.get('status')) != '1':
        raise AmapError('高德 Web 服务返回失败：' + str(data.get('info') or '未知错误')[:80])
    return data


def web_context(longitude, latitude):
    location = f'{longitude:.6f},{latitude:.6f}'
    regeo = _web_get('/v3/geocode/regeo', {'location': location, 'extensions': 'base'})['regeocode']
    groups = {}
    for kind, keyword in [('school', '学校'), ('park', '公园'), ('service', '社区服务中心')]:
        payload = _web_get('/v5/place/around', {
            'location': location, 'keywords': keyword, 'radius': 1200,
            'page_size': 8, 'show_fields': 'business',
        })
        groups[kind] = [compact_poi(item, 'amap-web') for item in payload.get('pois', [])[:8]]
    return {'address': regeo.get('formatted_address', ''), 'groups': groups,
            'calls': ['v3/geocode/regeo', 'v5/place/around']}


def compact_poi(item, source):
    return {key: item.get(key) for key in ('id', 'name', 'type', 'address', 'location', 'distance') if item.get(key) not in (None, '')} | {'source': source}


class AmapMcp:
    def __init__(self):
        key = (os.getenv('AMAP_MCP_KEY') or os.getenv('AMAP_WEBSERVICE_KEY') or '').strip()
        if not key:
            raise AmapError('未配置高德 MCP Key')
        self.url = 'https://mcp.amap.com/mcp?' + urlencode({'key': key})
        self.session = requests.Session()
        self.headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        self.next_id = 0
        self.initialized = False

    def request(self, method, params=None):
        self.next_id += 1
        body = {'jsonrpc': '2.0', 'id': self.next_id, 'method': method}
        if params is not None:
            body['params'] = params
        try:
            response = self.session.post(self.url, json=body, headers=self.headers, timeout=(10, 25))
            response.raise_for_status()
            if response.headers.get('Mcp-Session-Id'):
                self.headers['Mcp-Session-Id'] = response.headers['Mcp-Session-Id']
            if 'text/event-stream' in response.headers.get('content-type', ''):
                packets = [json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith('data:') and line[5:].strip() != '[DONE]']
                packet = next((p for p in reversed(packets) if p.get('id') == self.next_id), None)
            else:
                packet = response.json()
        except (requests.RequestException, ValueError, TypeError) as exc:
            raise AmapError('高德 MCP 连接失败') from exc
        if not isinstance(packet, dict) or packet.get('error'):
            raise AmapError('高德 MCP 工具返回失败')
        return packet.get('result', {})

    def connect(self):
        result = self.request('initialize', {
            'protocolVersion': '2025-03-26', 'capabilities': {},
            'clientInfo': {'name': 'garden-street', 'version': '1.0.0'},
        })
        self.headers['MCP-Protocol-Version'] = result.get('protocolVersion', '2025-03-26')
        self.session.post(self.url, json={'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers=self.headers, timeout=10)
        self.initialized = True
        return {tool.get('name') for tool in self.request('tools/list').get('tools', [])}

    def call(self, name, arguments):
        result = self.request('tools/call', {'name': name, 'arguments': arguments})
        if result.get('isError'):
            raise AmapError('高德 MCP 工具调用失败')
        texts = [part.get('text', '') for part in result.get('content', []) if part.get('type') == 'text']
        if not texts:
            return {}
        try:
            return json.loads(texts[0])
        except ValueError:
            return {'text': texts[0]}


def mcp_context(longitude, latitude, categories):
    client = AmapMcp()
    tools = client.connect()
    if 'maps_around_search' not in tools:
        raise AmapError('高德 MCP 未提供周边搜索工具')
    results = []
    calls = []
    for keyword in categories[:2]:
        payload = client.call('maps_around_search', {
            'location': f'{longitude:.6f},{latitude:.6f}', 'keywords': keyword, 'radius': '1200',
        })
        calls.append('maps_around_search:' + keyword)
        if isinstance(payload, dict):
            items = payload.get('pois') or payload.get('data', {}).get('pois') or []
            results.extend(compact_poi(item, 'amap-mcp') for item in items[:8] if isinstance(item, dict))
    return {'pois': results, 'calls': calls}
