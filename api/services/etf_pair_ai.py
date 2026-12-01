"""On-demand LongbridgeAI research. Never imported by the trading worker."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from api.services import pair_major_events as major_events
from api.services import pair_deepseek as backup
from api.services import pair_event_review as event_review
import sqlite3


class PairResearchRequest(BaseModel):
    allow_deepseek: bool = False
    market: Literal['us', 'hk', 'cn']
    long_symbol: str = Field(min_length=1, max_length=24)
    short_symbol: str = Field(min_length=1, max_length=24)


class ResearchError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ResearchInterrupted(ResearchError):
    """An explicit provider question must not trigger a paid backup request."""


class Factor(BaseModel):
    score: int | None = Field(strict=True, ge=0, le=100)
    reason: str = Field(min_length=1, max_length=800)
    source: str | None = Field(default=None, max_length=500)


class Leg(BaseModel):
    symbol: str
    fundamentals: Factor
    sentiment: Factor
    liquidity: Factor


class Answer(BaseModel):
    index_note: str | None = Field(default=None, max_length=600)
    index_source: str | None = Field(default=None, max_length=32)
    events: object = None  # A malformed optional event panel must not invalidate either leg.
    long: Leg
    short: Leg


FACTORS = ('fundamentals', 'sentiment', 'liquidity')
TTL = 900
_LOCK = threading.Lock()
MAX_JOBS = 128


@dataclass
class _Job:
    key: tuple[str, str, str, str, bool]
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    future: Future = field(default_factory=Future)
    started: float = field(default_factory=lambda: time.monotonic())
    finished: float | None = None


_JOBS: OrderedDict[str, _Job] = OrderedDict()


def _timeout_seconds() -> int:
    try:
        return max(30, min(900, int(os.getenv('ETF_PAIR_AI_TIMEOUT_SECONDS', '300'))))
    except ValueError:
        return 300


def _symbol(raw: str, market: str) -> str:
    s = raw.strip().upper()
    if market == 'us' and re.fullmatch(r'[A-Z][A-Z0-9-]{0,11}(?:\.US)?', s):
        return s.removesuffix('.US') + '.US'
    if market == 'hk' and re.fullmatch(r'\d{1,5}(?:\.HK)?', s, re.ASCII):
        return str(int(s.removesuffix('.HK'))) + '.HK'
    if market == 'cn' and re.fullmatch(r'\d{6}\.(?:SH|SZ)', s, re.ASCII):
        return s
    raise ResearchError(422, 'ETF 代码与市场不匹配；美股如 SOXL.US，港股如 7500.HK，沪深请带 .SH / .SZ。')


def _cli() -> str:
    custom = os.getenv('ETF_PAIR_AI_CLI')
    sidecar = Path(sys.executable).with_name('longbridge-pair-ai.exe' if os.name == 'nt' else 'longbridge-pair-ai')
    cli = custom or (str(sidecar) if sidecar.is_file() else shutil.which('longbridge'))
    if not cli:
        raise ResearchError(503, '缺少长桥 CLI，请安装支持 agent chat 的版本并完成 auth login。')
    return cli


def _cli_error(stderr: str, envelope: dict) -> ResearchError:
    # The CLI puts the run's error_message on stdout and may also report error.message on stderr.
    # Never send provider text, trace IDs or the contents of an answer to the UI.
    try:
        detail = json.loads(stderr)
    except ValueError:
        detail = stderr
    parts = []
    for item in (envelope, detail):
        if isinstance(item, dict):
            for obj in (item, item.get('error')):
                if isinstance(obj, dict):
                    parts.extend(str(obj[k]) for k in ('error_message', 'message', 'code') if isinstance(obj.get(k), (str, int)))
                elif isinstance(obj, str):
                    parts.append(obj)
        elif isinstance(item, str):
            parts.append(item)
    error = ' '.join(parts).lower().replace('_', ' ')
    if any(term in error for term in ('quota has been used up', 'quota exhausted', 'quota exceeded', 'insufficient quota', '额度已用完', '额度已耗尽')):
        return ResearchError(429, '长桥 AI 额度已用完，本次未生成评分。请在长桥查看 AI 额度，待额度恢复后再试。')
    if 'too many requests' in error or 'rate limit' in error or re.search(r'\b429\b', error):
        return ResearchError(429, '长桥 AI 请求过于频繁，请稍后再试。')
    if 'unrecognized subcommand' in error:
        return ResearchError(503, '长桥 CLI 不支持 agent chat，请升级或设置 ETF_PAIR_AI_CLI。')
    if re.search(r'\b403\b', error) or 'forbidden' in error or 'permission denied' in error:
        return ResearchError(403, '长桥拒绝了 AI 研究请求，请检查当前账户的 LongbridgeAI 访问权限。')
    if re.search(r'\b401\b', error) or any(term in error for term in ('unauthorized', 'not authenticated', 'token expired', 'auth login')):
        return ResearchError(503, '长桥登录状态无效，请在设置中重新授权长桥 AI。')
    if any(term in error for term in ('connection refused', 'connection reset', 'dns error', 'error sending request')):
        return ResearchError(502, '连接长桥 AI 服务失败，请检查后端网络后重试。')
    return ResearchError(502, '长桥 AI 研究失败，未能确定具体原因，本次未生成评分。')


def _agent(args: list[str], remaining: float, timeout: int) -> dict:
    try:
        p = subprocess.run([_cli(), '--format', 'json', 'agent', *args],
                           stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8', errors='replace',
                           timeout=remaining, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as exc:
        raise ResearchError(504, f'长桥 AI 在 {timeout} 秒内未返回完整研究结果，本次未生成评分。请稍后重试。') from exc
    except OSError as exc:
        raise ResearchError(503, '无法启动长桥 CLI，请检查 ETF_PAIR_AI_CLI。') from exc
    try:
        data = json.loads(getattr(p, 'stdout', '') or '')
    except ValueError:
        data = None
    if p.returncode or (isinstance(data, dict) and (data.get('status') == 'failed' or data.get('error'))):
        raise _cli_error(p.stderr or '', data if isinstance(data, dict) else {})
    if not isinstance(data, dict):
        raise ResearchError(502, '长桥 AI 未返回有效的研究结果，请重试。')
    return data


def _scope_answer(envelope: dict, shared: bool = False) -> list[str] | None:
    # Only the preselected read-only research dimensions; never confirm other actions.
    interrupt = envelope.get('interrupt')
    if not isinstance(interrupt, dict):
        return None
    qs = interrupt.get('questions')
    if not isinstance(qs, list) or len(qs) != 1 or not isinstance(qs[0], dict):
        return None
    q = qs[0]
    question = q.get('question')
    # Match research-scope vocabulary only; send our own fixed scope, not arbitrary provider text.
    scope_words = (r'(?:请问|请|您|你|希望|想要|想|需要|倾向于|采用|选择|关注|侧重|重点|分析|研究|优先|使用|考察|'
                   r'从|对|的|哪|些|个|几|种|项|客观|具体|指标|评分|评估|维度|进行|此次|本次|这次|来|哪些方面)+')
    if not isinstance(question, str) or len(question) > 64 or '维度' not in question or not re.fullmatch(scope_words + r'[？?]?', question):
        return None
    answer = '基本面、市场情绪、流动性三个维度全部分析，仅使用公开资料，不查询账户或执行操作。'
    if shared:
        answer = '分析市场情绪、流动性和共享重大事件，按初始请求返回。仅使用公开资料，不查询账户或执行操作。'
    chat, msg, tool = envelope.get('chat_uid'), str(envelope.get('message_id', '')), interrupt.get('tool_call_id')
    if not all(isinstance(x, str) and re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,179}', x) for x in (chat, tool, msg)) or envelope.get('message_id') is None:
        return None
    answers = json.dumps({tool: {question: answer}}, ensure_ascii=False)
    return ['continue', 'chatbot', chat, msg, '--answers-json', answers]


def _research(long: str, short: str, owner: str = "", market: str = "us", allow_deepseek: bool = False) -> dict:
    now = datetime.now(timezone.utc)
    prompt = f'''截至 {now.date().isoformat()}（UTC），用公开资料研究以下两个 ETF，评估未来 1–5 个交易日持有每只 ETF 本身的有利程度。
多头腿 long={long}，反向腿 short={short}。识别实际跟踪标的与杠杆方向，区分底层基本面和反向 ETF 收益方向，不要用 ETF 自身市盈率或机械地用 100 减另一腿得分。
每腿三个独立维度：fundamentals 底层指数/行业盈利与估值；sentiment 近期新闻、资金流与市场情绪；liquidity 产品自身成交、价差和流动性。0=最不利，50=中性，100=最有利。
这是无人值守的只读研究。直接按上述口径给出结果，不要发起澄清、让用户选择分析方向或等待确认；信息不足用 null。默认采用最近已收盘交易日，两个产品等权评价。仅使用公开市场数据，不查询账户、持仓或订单，不执行操作。每项给出简短中文 reason 和可追溯的 source（资料标题或发布机构及数据日期），不要编造依据。找不到充足资料就给 score:null 并在 reason 说明，不给中性占位分。
只返回一个 JSON 对象，顶层 long、short；每项包含原样 symbol、fundamentals、sentiment、liquidity；三个维度格式均为 {{"score":整数或null,"reason":"解释","source":"来源与日期或null"}}。'''
    shared = {long, short} == {'SOXL.US', 'SOXS.US'}
    scope = major_events.event_scope(market, long, short)
    context = major_events.load_context(now, scope)
    if shared:
        prompt = prompt.replace('每腿三个独立维度：fundamentals 底层指数/行业盈利与估值；', '每腿只研究两个维度：').replace('三个维度格式均为', '情绪和流动性格式均为')
        prompt += ' 基本面由独立共享评分卡计算。fundamentals 固定返回 {"score":null,"reason":"见共享指数基本面","source":null}，不要另行研究或评分。'
        prompt = prompt.replace("sentiment 近期新闻、资金流与市场情绪", "sentiment 可观测的资金流与市场情绪")
    prompt += major_events.prompt_for(context)
    try:
        envelope = _longbridge_answer(prompt, shared)
        return _parse_answer(envelope, long, short, context)
    except ResearchError as primary:
        if not allow_deepseek or isinstance(primary, ResearchInterrupted) or primary.status not in {429, 502, 503, 504}:
            raise
        config = backup.settings(owner)
        if not config:
            raise ResearchError(primary.status, f'{primary} 未启用备用：当前账号的大语言模型设置未保存 DeepSeek 提供商或 Key。') from None
        evidence = backup.collect_evidence(long, short, market, shared, now)
        underlying = scope.get('underlying')
        if underlying:
            for key, row in context['events'].items():
                if row.get('symbol') == underlying and row.get('excerpt'):
                    evidence['U' + key] = dict(symbol=underlying, factors=['fundamentals'], title=row['title'],
                        excerpt=row['excerpt'], source=row['source'], date=row['published_at'][:10])
        if not evidence and not (context and context['events']):
            raise ResearchError(503, f'{primary} 本次没有可核查的公开资料，未调用 DeepSeek。') from None
        template = {side: dict(symbol=symbol, **{k: dict(score=None, reason='资料不足', source=None) for k in FACTORS})
                    for side, symbol in [('long', long), ('short', short)]}
        template['events'] = []
        prompt += ('\n备用模式：不能联网，只使用提供的材料。每项 source 只能填一个同标的且对应 factors 的材料 ID。'
                   '若提供共同标的 U 类资料，两腿仅 fundamentals 可引用；必须有具体经营或估值事实。成交额不能代表资金流或价差。'
                   '若有 F 类资料，可在顶层 index_note 用一句中文解读其中一项并将 index_source 填为该 F 编号；不另给指数分。'
                   '请按此结构逐项填写，有依据用材料编号替换 source，无依据保留 null 并说明原因。不要省略两腿或用底层股票代码替代 ETF：'
                   + json.dumps(template, ensure_ascii=False, separators=(',', ':')) + '\n额外公开材料 JSON：' + json.dumps(evidence, ensure_ascii=False))
        primary_reason = {429:'额度或限流',502:'服务或返回结果异常',503:'服务不可用',504:'研究超时'}[primary.status]
        try:
            text = backup.completion(config, prompt)
            result = _parse_answer({'status':'succeeded', 'answer':text}, long, short, context, 'DeepSeek', evidence)
        except ResearchError as secondary:
            raise ResearchError(secondary.status, f'长桥未完成评分（{primary_reason}）；{secondary}') from None
        result.update(model=config[1], fallback_reason=primary_reason)
        return result


def _longbridge_answer(prompt, shared):
    timeout = _timeout_seconds()
    deadline = time.monotonic() + timeout
    envelope = _agent(['chat', 'chatbot', prompt], timeout, timeout)
    if envelope.get('status') == 'interrupted':
        resume = _scope_answer(envelope, shared)
        if resume:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ResearchError(504, f'长桥 AI 研究超过 {timeout} 秒，未生成评分。')
            envelope = _agent(resume, remaining, timeout)
    return envelope


def _deepseek_answer(text, long, short):
    # Pair identity is mandatory. One malformed dimension must not discard valid siblings.
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        raise ResearchError(502, 'DeepSeek 的回答不是有效 JSON，未采用。') from None
    data = {}
    has_dimensions = False
    for side, expected in [('long', long), ('short', short)]:
        leg = payload.get(side) if isinstance(payload, dict) else None
        if not isinstance(leg, dict):
            raise ResearchError(502, f'DeepSeek 缺少 {side}（{expected}）的评分对象。')
        symbol = leg.get('symbol')
        aliases = (expected, expected.removesuffix('.US'))
        if not isinstance(symbol, str) or symbol.strip().upper() not in aliases:
            raise ResearchError(502, f'DeepSeek 返回的 {side} 标的与 {expected} 不匹配，未采用。')
        row = {'symbol': expected}
        for key in FACTORS:
            raw = leg.get(key)
            has_dimensions |= key in leg
            factor = Factor(score=None, reason='模型未提供该项评分。')
            if isinstance(raw, dict):
                score = raw.get('score')
                if isinstance(score, str) and re.fullmatch(r'[0-9]{1,3}', score.strip()):
                    score = int(score)
                elif isinstance(score, float) and 0 <= score <= 100 and score.is_integer():
                    score = int(score)
                try:
                    factor = Factor(score=score, reason=raw['reason'].strip(), source=raw.get('source'))
                except (AttributeError, KeyError, ValidationError):
                    factor = Factor(score=None, reason='该项评分或说明格式不符，未采用。')
            row[key] = factor
        data[side] = row
    if not has_dimensions:
        raise ResearchError(502, 'DeepSeek 两腿均未返回任何评分维度，未采用。')
    for key, limit in [('index_note', 600), ('index_source', 32)]:
        if isinstance(payload.get(key), str) and len(payload[key]) <= limit:
            data[key] = payload[key]
    return Answer(**data, events=payload.get('events'))


def _parse_answer(envelope, long, short, context, provider='LongbridgeAI', evidence=None):
    shared = {long, short} == {'SOXL.US', 'SOXS.US'}
    try:
        if isinstance(envelope, dict) and envelope.get('status') == 'interrupted':
            raise ResearchInterrupted(502, '长桥 AI 暂停研究并要求补充信息，未返回评分（非授权超时）。请重试。')
        if not isinstance(envelope, dict) or envelope.get('status') != 'succeeded':
            raise ValueError('incomplete agent result')
        text = envelope['answer'].strip()
        fence = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S | re.I)
        body = fence[1] if fence else text
        answer = _deepseek_answer(body, long, short) if provider == 'DeepSeek' else Answer.model_validate_json(body)
        if (answer.long.symbol, answer.short.symbol) != (long, short):
            raise ValueError('pair mismatch')
        legs = {}
        for name, leg in [('long', answer.long), ('short', answer.short)]:
            row = leg.model_dump()
            for k in FACTORS:
                factor = row[k]
                if not factor['reason'].strip():
                    raise ValueError('empty reason')
                if evidence is not None:
                    item = evidence.get(factor['source'])
                    underlying = context['scope'].get('underlying') if context else None
                    if not item or k not in item['factors'] or not (item['symbol'] == leg.symbol or
                            (k == 'fundamentals' and underlying and item['symbol'] == underlying)):
                        if factor['score'] is not None or factor['source']:
                            factor.update(score=None, source=None, reason='缺少此项可核对的公开资料。')
                    else:
                        factor['source'] = f"{item['source']} · {item['date']} · {item['title']}"
                if (factor['source'] or '').strip().lower() in ('', 'null', 'none', 'n/a', '无'):
                    factor['source'] = None
                    if factor['score'] is not None:
                        factor.update(score=None, reason='长桥 AI 未提供该分数的资料出处。')
            if shared:
                row['fundamentals'] = dict(score=None, reason='见共享指数基本面', source=None)
            scores = [row[k]['score'] for k in FACTORS]
            row['overall'] = round(sum(scores) / len(scores), 1) if None not in scores else None
            legs[name] = row
    except (ValueError, KeyError, AttributeError, TypeError, ValidationError) as exc:
        raise ResearchError(502, f'{provider} 未返回完整、有效的配对评分，请重试。') from exc
    if context is not None:
        legs['major_events'] = major_events.summarize(context, answer.events)
        if shared:
            legs['major_events']['inputs'] = list(context['events'].values())
        legs['major_events']['provider'] = provider
    if evidence and answer.index_note and (item := evidence.get(answer.index_source)) and item['symbol'] == 'index':
        legs['index_note'] = dict(text=answer.index_note, source=f"{item['title']} · {item['score']} 分 · {item['date']}")
    return dict(legs, provider=provider, generated_at=datetime.now(timezone.utc).isoformat())


def _run_job(job: _Job) -> None:
    try:
        result = _research(job.key[2], job.key[3], job.key[0], job.key[1], job.key[4])
        if result.get('major_events') is not None and {job.key[2], job.key[3]} == {'SOXL.US', 'SOXS.US'}:
            try:
                result['review_save'] = event_review.save(job.key[0], result['generated_at'], result['major_events'])
            except (OSError, sqlite3.Error):
                result['review_save'] = 'unavailable'  # An archive problem must not discard the score.
            result['major_events'].pop('inputs', None)
    except Exception as exc:
        error = exc if isinstance(exc, ResearchError) else ResearchError(502, '配对 AI 研究未完成，请重试。')
        with _LOCK:
            job.finished = time.monotonic()
            job.future.set_exception(error)
    else:
        with _LOCK:
            job.finished = time.monotonic()
            job.future.set_result(result)


def _expired(job: _Job) -> bool:
    return job.finished is not None and time.monotonic() - job.finished >= TTL


def _get_or_start(owner: str, request: PairResearchRequest) -> tuple[_Job, bool]:
    long, short = (_symbol(s, request.market) for s in (request.long_symbol, request.short_symbol))
    if long == short:
        raise ResearchError(422, '多头和反向 ETF 不能是同一标的。')
    key = (owner, request.market, long, short, request.allow_deepseek)
    with _LOCK:
        for jid in [j.id for j in _JOBS.values() if _expired(j)]:
            del _JOBS[jid]
        for j in reversed(_JOBS.values()):
            if j.key == key and (j.finished is None or j.future.exception() is None):
                return j, j.finished is not None
        if sum(j.finished is None for j in _JOBS.values()) >= 2:
            raise ResearchError(429, '已有两项配对 AI 研究在运行，请稍后再试。')
        if len(_JOBS) >= MAX_JOBS:
            del _JOBS[next(j.id for j in _JOBS.values() if j.finished is not None)]
        job = _Job(key)
        _JOBS[job.id] = job
        try:
            threading.Thread(target=_run_job, args=(job,), daemon=True, name='etf-pair-research').start()
        except RuntimeError as exc:
            del _JOBS[job.id]
            raise ResearchError(503, '无法启动配对 AI 研究，请稍后重试。') from exc
        return job, False


def _snapshot(job: _Job, cached: bool) -> dict:
    with _LOCK:
        payload = dict(job_id=job.id, elapsed_seconds=int((job.finished if job.finished is not None else time.monotonic()) - job.started))
        if not job.future.done():
            return dict(payload, status='running')
        error = job.future.exception()
        if error is not None:
            return dict(payload, status='failed', error=str(error))
        return dict(payload, status='succeeded', result=dict(job.future.result(), cached=cached))


def start_research(owner: str, request: PairResearchRequest) -> dict:
    return _snapshot(*_get_or_start(owner, request))


def research_status(owner: str, job_id: str) -> dict:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None or job.key[0] != owner or _expired(job):
            raise ResearchError(404, '研究任务不存在或已过期，请重新发起评分。')
    return _snapshot(job, False)


def score_pair(owner: str, request: PairResearchRequest) -> dict:
    # Compatibility for existing synchronous API clients. Shares the same quotas and cache.
    job, cached = _get_or_start(owner, request)
    return dict(job.future.result(), cached=cached)
