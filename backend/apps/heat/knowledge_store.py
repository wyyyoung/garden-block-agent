"""File-backed knowledge library. One graph JSON, immutable revisions and atomic writes."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from filelock import FileLock
from jsonschema import Draft7Validator

ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,100}$')
SCHEMA_PATH = Path(__file__).resolve().parents[3] / 'shared' / 'knowledge.schema.json'

class KnowledgeError(ValueError):
    pass

class Conflict(KnowledgeError):
    pass

def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def root():
    value=Path(getattr(settings,'HEAT_KNOWLEDGE_ROOT',None) or os.getenv('HEAT_KNOWLEDGE_ROOT') or Path(settings.HEAT_STATIC_DATA_ROOT)/'知识图谱')
    if not value.parent.is_dir(): raise KnowledgeError('知识图谱数据目录不可用')
    value.mkdir(exist_ok=True)
    return value

def safe_id(value):
    if not isinstance(value,str) or not ID_RE.fullmatch(value): raise KnowledgeError('标识格式错误')
    return value

def folder(name):
    path=root()/name;path.mkdir(exist_ok=True);return path

def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name('.'+path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with temp.open('x',encoding='utf-8') as f:
            json.dump(value,f,ensure_ascii=False,indent=2,allow_nan=False);f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if temp.exists(): temp.unlink()

def read_json(path):
    try: return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except FileNotFoundError: raise KnowledgeError('文件不存在')
    except (ValueError,UnicodeError): raise KnowledgeError('JSON 文件无法读取')

def schema():
    return read_json(SCHEMA_PATH)

def validate(graph):
    errors=sorted(Draft7Validator(schema()).iter_errors(graph),key=lambda e:str(list(e.path)))
    if errors:
        e=errors[0]; raise KnowledgeError(f"{'.'.join(map(str,e.path)) or '图谱'}：{e.message[:180]}")
    if len(json.dumps(graph,ensure_ascii=False).encode())>8*1024*1024: raise KnowledgeError('图谱超过 8 MB')
    groups={}
    for group in ('documents','sources','nodes','edges','rules'):
        ids=[x['id'] for x in graph[group]]
        if len(ids)!=len(set(ids)): raise KnowledgeError(f'{group} 存在重复 ID')
        groups[group]={x['id']:x for x in graph[group]}
    if set(groups['nodes']) & set(groups['edges']): raise KnowledgeError('实体与关系 ID 不得相同')
    for source in graph['sources']:
        if source['documentId'] not in groups['documents']: raise KnowledgeError('证据文档不存在')
    for node in graph['nodes']:
        if any(x not in groups['sources'] for x in node['sourceIds']): raise KnowledgeError('实体证据不存在')
    for edge in graph['edges']:
        if edge['source'] not in groups['nodes'] or edge['target'] not in groups['nodes']: raise KnowledgeError('关系端点不存在')
        if not edge['sourceIds'] or any(x not in groups['sources'] for x in edge['sourceIds']): raise KnowledgeError('关系缺少有效证据')
    for rule in graph['rules']:
        if not rule['edgeIds'] or any(x not in groups['edges'] for x in rule['edgeIds']): raise KnowledgeError('规则缺少关联关系')
        if rule['kind']=='pair' and rule.get('targetClass') is None: raise KnowledgeError('方向规则缺少目标地类')
        if rule['kind']=='strategy' and not rule.get('strategyId'): raise KnowledgeError('策略规则缺少策略 ID')
    return graph

def graph_hash(graph):
    value={k:v for k,v in graph.items() if k not in ('contentHash','updatedAt','createdAt','revision','filename')}
    return digest(value)

def graph_path(graph_id):
    return root()/(safe_id(graph_id)+'.json')

def load(graph_id,revision=None):
    path=graph_path(graph_id) if revision is None else folder('_history')/safe_id(graph_id)/f'revision_{int(revision):04d}.json'
    graph=validate(read_json(path))
    if graph['graphId']!=graph_id: raise KnowledgeError('图谱 ID 与文件名不一致')
    if graph['contentHash']!=graph_hash(graph): raise KnowledgeError('图谱内容已变化，请重新导入')
    return graph

def list_graphs():
    rows=[];issues=[]
    for path in sorted(root().glob('*.json'),reverse=True):
        if path.name.startswith('_'): continue
        try:
            g=load(path.stem)
            rows.append({k:g[k] for k in ('graphId','name','revision','contentHash','updatedAt')} | {'nodeCount':len(g['nodes']),'edgeCount':len(g['edges'])})
        except KnowledgeError: issues.append(path.name)
    return {'graphs':rows,'invalidFiles':issues}

def binding():
    path=root()/'_binding.json'
    return read_json(path) if path.exists() else {'graphId':None}

def bound_graph():
    b=binding()
    if not b.get('graphId'): return None
    g=load(b['graphId'])
    if g['revision']!=b['revision'] or g['contentHash']!=b['contentHash']: raise Conflict('图谱版本已变化，请重新选择')
    return g

def bind(graph_id):
    with FileLock(str(root()/'_library.lock'),timeout=10):
        g=load(graph_id) if graph_id else None
        b={k:g[k] for k in ('graphId','revision','contentHash','name')} if g else {'graphId':None}
        atomic(root()/'_binding.json',b);return b

def delete(graph_id):
    """Delete one graph and its immutable revisions without touching shared sources."""
    graph_id=safe_id(graph_id)
    with FileLock(str(root()/'_library.lock'),timeout=10):
        graph=load(graph_id)
        path=graph_path(graph_id)
        history=folder('_history')/graph_id
        if path.exists():path.unlink()
        if history.exists():shutil.rmtree(history)
        if binding().get('graphId')==graph_id:
            atomic(root()/'_binding.json',{'graphId':None})
        return {'deleted':True,'graphId':graph_id,'name':graph['name']}

def create(graph, job_id=None):
    value=copy.deepcopy(graph)
    graph_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'_'+uuid.uuid4().hex[:12]
    value.update(schemaVersion='1.0',graphId=graph_id,revision=1,createdAt=now(),updatedAt=now(),contentHash='')
    value.setdefault('documents',[]);value.setdefault('sources',[]);value.setdefault('rules',[]);value.setdefault('viewState',{})
    value['contentHash']=graph_hash(value);validate(value)
    with FileLock(str(root()/'_library.lock'),timeout=10):
        if job_id:
            marker=folder('_jobs')/(safe_id(job_id)+'.result')
            if marker.exists():
                saved=read_json(marker)
                if graph_path(saved['graphId']).exists(): return load(saved['graphId'])
                value=saved;graph_id=value['graphId']
            else: atomic(marker,value)
        if graph_path(graph_id).exists(): raise Conflict('图谱文件已存在，请重试')
        atomic(graph_path(graph_id),value)
        atomic(folder('_history')/graph_id/'revision_0001.json',value)
    return value

def save(graph_id,value,expected_revision):
    value=copy.deepcopy(value)
    with FileLock(str(root()/'_library.lock'),timeout=10):
        old=load(graph_id)
        if expected_revision!=old['revision']: raise Conflict('已有更新版本，请重新打开后保存')
        old_sources={s['id']:s for s in old['sources']}
        changed_sources={s['id'] for s in value['sources'] if old_sources.get(s['id'])!=s}
        # Changed facts cannot inherit their old reviewed state without an explicit review action.
        for group in ('nodes','edges','rules'):
            previous={x['id']:x for x in old[group]}
            for item in value[group]:
                before=previous.get(item['id'])
                if before and {k:v for k,v in item.items() if k!='reviewed'}!={k:v for k,v in before.items() if k!='reviewed'}:
                    item['reviewed']=False
                if set(item.get('sourceIds',[])) & changed_sources:item['reviewed']=False
        value.update(graphId=graph_id,revision=old['revision']+1,createdAt=old['createdAt'],updatedAt=now(),contentHash='')
        value['contentHash']=graph_hash(value);validate(value)
        atomic(folder('_history')/graph_id/f"revision_{value['revision']:04d}.json",value)
        atomic(graph_path(graph_id),value)
        if binding().get('graphId')==graph_id:
            atomic(root()/'_binding.json',{k:value[k] for k in ('graphId','revision','contentHash','name')})
        return value

def new_graph(name='新建图谱'):
    return create({'name':name,'nodes':[],'edges':[]})

def effective_policy(base,areas=None):
    """Only reviewed, supported, applicable upper bounds can tighten existing rules."""
    result=copy.deepcopy(base);graph=bound_graph()
    if graph is None: return result
    result['knowledge']={k:graph[k] for k in ('graphId','revision','contentHash')}
    edges={e['id']:e for e in graph['edges']}
    applied=[];pending=[]
    for rule in graph['rules']:
        if not rule['reviewed'] or not all(edges[e]['reviewed'] for e in rule['edgeIds']): continue
        if rule['conditions'].strip():
            pending.append(rule['id']);continue
        source=rule['sourceClass']
        if areas is not None and not areas.get(source,0): continue
        kind=rule['kind'];group={'source':'sourceRatios','pair':'pairRatios','strategy':'strategyRatios'}[kind]
        key=str(source) if kind=='source' else f"{source}>{rule['targetClass']}" if kind=='pair' else f"{rule['strategyId']}:{source}"
        original=result[group].get(key,1 if kind=='strategy' else 0)
        result[group][key]=min(original,rule['ratio'])
        applied.append(rule['id'])
    result['knowledge']['appliedRuleIds']=applied;result['knowledge']['conditionalRuleIds']=pending
    return result

def retrieve(graph,profile,text,context):
    """Lexical/domain retrieval plus two graph hops; always include numerical rule evidence."""
    sources={s['id']:s for s in graph['sources']};nodes={n['id']:n for n in graph['nodes']}
    available={r['id'] for r in profile['rules'] if r['available']}
    classes={c['code'] for c in profile['classes']}
    query=' '.join([text or '']+[x.get('label','') for x in context or []])
    selected={n['id'] for n in graph['nodes'] if n.get('strategyId') in available or n.get('landClass') in classes or any(term and term in query for term in [n['label']]+n.get('aliases',[]))}
    chosen=set()
    for _ in range(2):
        for e in graph['edges']:
            if e['source'] in selected or e['target'] in selected:
                chosen.add(e['id'])
        for e in graph['edges']:
            if e['id'] in chosen: selected.update((e['source'],e['target']))
    for rule in graph['rules']:
        if rule['sourceClass'] in classes: chosen.update(rule['edgeIds'])
    edges=[e for e in graph['edges'] if e['id'] in chosen]
    for e in edges: selected.update((e['source'],e['target']))
    evidence={s for e in edges for s in e['sourceIds']}
    subset={'graphId':graph['graphId'],'revision':graph['revision'],'contentHash':graph['contentHash'],'nodes':[n for n in graph['nodes'] if n['id'] in selected],'edges':edges,'sources':[sources[s] for s in sorted(evidence)],'rules':[r for r in graph['rules'] if any(e in chosen for e in r['edgeIds'])]}
    if not edges: raise KnowledgeError('当前图谱没有相关规划知识')
    if len(json.dumps(subset,ensure_ascii=False))>60000: raise KnowledgeError('相关知识过多，请缩小图谱范围')
    return subset

def validate_citations(items,subset):
    nodes={n['id']:n for n in subset['nodes']};edges={e['id']:e for e in subset['edges']};sources={s['id']:s for s in subset['sources']}
    for item in items:
        ns=item.get('usedNodeIds');es=item.get('usedEdgeIds');ss=item.get('sourceIds')
        if not all(isinstance(ids,list) and ids and all(isinstance(x,str) for x in ids) for ids in (ns,es,ss)):
            raise KnowledgeError('推荐缺少知识引用，请重试')
        if any(n not in nodes for n in ns) or any(e not in edges for e in es) or any(s not in sources for s in ss):
            raise KnowledgeError('推荐引用与当前图谱不一致')
        endpoints={p for e in es for p in (edges[e]['source'],edges[e]['target'])}
        evidence={s for e in es for s in edges[e]['sourceIds']}
        if not endpoints.issubset(set(ns)) or not set(ss).issubset(evidence): raise KnowledgeError('推荐证据链不完整')
        if any(not set(edges[e]['sourceIds']) & set(ss) for e in es): raise KnowledgeError('关系缺少原文引用')
        strategies={nodes[n].get('strategyId') for n in endpoints}
        land={nodes[n].get('landClass') for n in endpoints if nodes[n].get('landClass') is not None}
        if item['id'] not in strategies: raise KnowledgeError('引用知识不支持当前策略')
        if land and item['sourceClass'] not in land: raise KnowledgeError('引用知识与源地类不匹配')
    return items

def record_recommendation(graph,items,subset,profile):
    run_id=uuid.uuid4().hex
    record={'runId':run_id,'createdAt':now(),'graphId':graph['graphId'],'revision':graph['revision'],'contentHash':graph['contentHash'],'profileToken':profile['profileToken'],'measures':items,'usedNodeIds':sorted({x for i in items for x in i['usedNodeIds']}),'usedEdgeIds':sorted({x for i in items for x in i['usedEdgeIds']}),'sources':[s for s in subset['sources'] if any(s['id'] in i['sourceIds'] for i in items)]}
    atomic(folder('_runs')/(run_id+'.json'),record);return record

def validate_conditions(items):
    graph=bound_graph()
    if not graph:return
    edges={e['id']:e for e in graph['edges']}
    for rule in graph['rules']:
        if not rule['reviewed'] or not rule['conditions'].strip() or not all(edges[e]['reviewed'] for e in rule['edgeIds']):continue
        for item in items:
            if item['sourceClass']!=rule['sourceClass']:continue
            if rule['kind']=='strategy' and item['id']!=rule.get('strategyId'):continue
            if rule['kind']=='pair' and item.get('targetClass')!=rule.get('targetClass'):continue
            raise KnowledgeError('需确认专业条件：'+rule['conditions'][:160])

