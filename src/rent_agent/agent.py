"""Bounded model and tool execution. Only rendered facts leave this module."""
from __future__ import annotations

import asyncio
import json

from rent_agent.assistant.tools import EVIDENCE_TOOLS
from rent_agent.assistant.middleware import prepare_model
from rent_agent.assistant.output import AnswerDraft, fallback_answer, render_answer, validate_answer
from rent_agent.assistant.run_context import bind_run
from rent_agent.provider import ModelUnavailable


FINAL_INSTRUCTION = '\n本轮工具调用已经结束。只输出符合约定的最终 JSON，不要调用工具。'


def _tool_call(message):
    calls = message.get('tool_calls')
    if not isinstance(calls, list) or not calls or not isinstance(calls[0], dict):
        return None
    call = calls[0]
    function = call.get('function')
    if (not isinstance(function, dict) or not isinstance(call.get('id'), str)
            or not isinstance(function.get('name'), str) or not isinstance(function.get('arguments'), str)
            or len(function['arguments']) > 48 * 1024 or len(call['id']) > 128):
        return None
    return {'id': call['id'], 'type': 'function',
            'function': {'name': function['name'], 'arguments': function['arguments']}}


def _render(content, snapshot):
    if not isinstance(content, str) or len(content) > 48 * 1024 or validate_answer(content, snapshot):
        return None
    draft = AnswerDraft.model_validate_json(
        content.strip().removeprefix('```json').removesuffix('```').strip()
    )
    return render_answer(draft, snapshot)


async def answer(service, model, tools, config, binding, conversation, uploads_root, save_comparison):
    history = [{'role': message['role'], 'content': message['text'] or '见本轮上传的截图。'}
               for message in conversation[-16:]
               if message['role'] == 'user' or message['status'] == 'completed']
    declarations = {tool.name: {'type': 'function', 'function': {
        'name': tool.name, 'description': tool.description, 'parameters': tool.schema
    }} for tool in tools.values()}
    scratch = []
    comparison = None
    with bind_run(binding):
        for _ in range(config.max_complex_tool_calls + 3):
            system, enable_tools = await prepare_model(service, binding, conversation, uploads_root)
            available = {
                name: declaration for name, declaration in declarations.items()
                if (enable_tools and binding.tool_calls < binding.max_tool_calls
                    and (not binding.evidence_only or name in EVIDENCE_TOOLS))
            }
            binding.allowed_tool_names = set(available)
            prompt = [{'role': 'system', 'content': system}, *history, *scratch]
            message = await model(prompt, list(available.values()))
            if not isinstance(message, dict):
                raise ModelUnavailable('模型回复格式有误，请重试本轮。')
            call = _tool_call(message)
            if call and call['function']['name'] in available:
                name = call['function']['name']
                try:
                    arguments = json.loads(call['function']['arguments'])
                except (ValueError, RecursionError):
                    arguments = None
                result = await tools[name].execute(arguments)
                if (name == 'rent_compare' and isinstance(arguments, dict)
                        and arguments.get('action', 'compare') == 'compare'
                        and result.artifact.get('status') == 'ok' and result.artifact.get('items')):
                    comparison = {key: result.artifact[key] for key in ('revision', 'items')}
                    save_comparison(comparison)
                scratch += [
                    {'role': 'assistant', 'content': None, 'tool_calls': [call]},
                    {'role': 'tool', 'tool_call_id': call['id'], 'content': result.content},
                ]
                # Older results become receipts. Message/tool pairing stays intact.
                if len(scratch) >= 4:
                    previous = scratch[-3]
                    receipt = json.loads(previous['content'])
                    if receipt.get('status') == 'ok':
                        previous['content'] = json.dumps({key: receipt[key] for key in ('status', 'revision')
                                                           if key in receipt}, ensure_ascii=False)
                continue

            snapshot = await asyncio.to_thread(service.store.load, binding.scope)
            if (comparison and comparison['revision'] == snapshot.revision
                    and snapshot.active_mode != 'user_comparison'):
                selected = [item['listing_id'] for item in comparison['items']]
                return '已将所选房源放入结果区的对比栏。\n\n' + render_answer(
                    AnswerDraft(candidate_ids=selected), snapshot)
            rendered = None if message.get('tool_calls') else _render(message.get('content'), snapshot)
            if rendered is None:
                prompt[0] = {'role': 'system', 'content': system + FINAL_INSTRUCTION}
                try:
                    corrected = await model(prompt, [])
                except ModelUnavailable:
                    corrected = {}
                if isinstance(corrected, dict) and not corrected.get('tool_calls'):
                    rendered = _render(corrected.get('content'), snapshot)
            return rendered if rendered is not None else fallback_answer(snapshot)
        snapshot = await asyncio.to_thread(service.store.load, binding.scope)
        return fallback_answer(snapshot)
