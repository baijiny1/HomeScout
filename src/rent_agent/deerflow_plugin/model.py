"""Validate before native completion callbacks journal the canonical message.

This provider adapter has no Agent loop: tool decisions still return to the
official graph. It buffers a final draft, allows one format correction, and
renders authoritative facts before BaseChatModel emits completion callbacks.
"""
from __future__ import annotations

import asyncio
import json

from langchain_core.messages import SystemMessage
from langchain_core.messages.ai import add_usage
from langchain_openai import ChatOpenAI

from rent_agent.deerflow_plugin.output import (
    AnswerDraft,
    fallback_answer,
    render_answer,
    validate_answer,
)
from rent_agent.deerflow_plugin.run_context import current_binding


def canonical_message(message, snapshot, *, provider_calls=1, allow_tools=True):
    binding = current_binding()
    allowed = binding.allowed_tool_names if binding else set()
    if message.tool_calls and (not allow_tools or any(call['name'] not in allowed for call in message.tool_calls)):
        message = message.model_copy(update={'content': '', 'tool_calls': [], 'invalid_tool_calls': []})
    if binding is not None and len(message.tool_calls) > 1:
        # Mutations share one revision. Let the official loop replan after the first
        # result rather than execute dependent writes against the same old state.
        first = message.tool_calls[0]
        extra = {**message.additional_kwargs, 'rental_unexecuted_tool_calls': len(message.tool_calls) - 1}
        if 'tool_calls' in extra:
            extra['tool_calls'] = [call for call in extra['tool_calls'] if call.get('id') == first['id']]
        message = message.model_copy(update={'tool_calls': [first], 'additional_kwargs': extra})
    errors = validate_answer(message.text, snapshot) if not message.tool_calls else []
    if message.tool_calls:
        # A tool decision is executable data, never authority for housing prose.
        text = ''
    elif errors:
        text = fallback_answer(snapshot)
    else:
        draft = AnswerDraft.model_validate_json(message.text.strip().removeprefix('```json').removesuffix('```').strip())
        text = render_answer(draft, snapshot)
    return message.model_copy(update={'content': text, 'additional_kwargs': {
        **message.additional_kwargs, 'hide_from_ui': False, 'rental_validated': True,
        'rental_revision': snapshot.revision, 'rental_provider_calls': provider_calls,
        'rental_fallback': bool(errors), 'rental_validation_errors': errors}})


def _correction(messages, snapshot):
    valid = ([key for key, value in snapshot.comparison.candidates.items() if value.active]
             if snapshot.active_mode == 'user_comparison' and snapshot.comparison is not None else
             [row.listing_id for row in snapshot.candidates])
    instruction = '最终输出校验失败。仅纠正一次，不调用工具。只返回JSON对象，格式为 {"summary":"","candidate_ids":[],"reason_codes":{}}。summary必须为空字符串，reason_codes必须为空对象{}，不能填理由标签；事实由系统生成。候选ID只能选：' + json.dumps(valid)
    return [*messages, SystemMessage(instruction)]


class RentalDraftChatOpenAI(ChatOpenAI):
    disable_streaming: bool = True

    def _merge_usage(self, first, second):
        first_message, second_message = first.generations[0].message, second.generations[0].message
        if first_message.usage_metadata or second_message.usage_metadata:
            second_message.usage_metadata = add_usage(first_message.usage_metadata, second_message.usage_metadata)
        second.llm_output = self._combine_llm_outputs([first.llm_output, second.llm_output])
        return second

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        binding = current_binding()
        result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if binding is None or binding.scope is None or binding.store is None:
            return result
        snapshot = await asyncio.to_thread(binding.store.load, binding.scope)
        message = result.generations[0].message
        calls = 1
        if not message.tool_calls and validate_answer(message.text, snapshot):
            options = {key: value for key, value in kwargs.items() if key not in ('tools', 'tool_choice')}
            corrected = await super()._agenerate(_correction(messages, snapshot), stop=stop, run_manager=run_manager, **options)
            result = self._merge_usage(result, corrected)
            calls = 2
        if binding.cancel_event.is_set():
            raise asyncio.CancelledError
        snapshot = await asyncio.to_thread(binding.store.load, binding.scope)
        result.generations[0].message = canonical_message(result.generations[0].message, snapshot, provider_calls=calls, allow_tools=calls == 1)
        return result

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        binding = current_binding()
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if binding is None or binding.scope is None or binding.store is None:
            return result
        snapshot = binding.store.load(binding.scope)
        message = result.generations[0].message
        calls = 1
        if not message.tool_calls and validate_answer(message.text, snapshot):
            corrected = super()._generate(_correction(messages, snapshot), stop=stop, run_manager=run_manager,
                                          **{key: value for key, value in kwargs.items() if key not in ('tools', 'tool_choice')})
            result = self._merge_usage(result, corrected)
            calls = 2
        result.generations[0].message = canonical_message(result.generations[0].message, binding.store.load(binding.scope), provider_calls=calls, allow_tools=calls == 1)
        return result
