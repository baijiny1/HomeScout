"""Native host inputs and one-shot extraction through DeerFlow's model factory."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import stat
from pathlib import Path

from deerflow.agents.middlewares.message_utils import is_genuine_user_message
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import ValidationError

from rent_agent.rental.importing import ImportDraft, SourceInput
from rent_agent.rental.intent import IntentRejected

MAX_IMAGE_BYTES = 8 * 1024 * 1024


def is_rental_user_message(message):
    return (is_genuine_user_message(message)
            and not message.additional_kwargs.get('dynamic_context_reminder')
            and not message.additional_kwargs.get('durable_context_data'))


def human_text(message):
    from deerflow.utils.messages import ORIGINAL_USER_CONTENT_KEY, message_content_to_text
    original = (message.additional_kwargs or {}).get(ORIGINAL_USER_CONTENT_KEY)
    return original if isinstance(original, str) else message_content_to_text(message.content)


def _image_bytes(root, filename):
    """Never follow client paths. Open only a regular owner-scoped upload."""
    if not filename or Path(filename).name != filename or '/' in filename or '\\' in filename:
        raise ValueError('Invalid upload name')
    path = root / filename
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or path.is_symlink()
            or getattr(before, 'st_file_attributes', 0) & 1024 or before.st_size > MAX_IMAGE_BYTES):
        raise ValueError('Unsafe or oversized upload')
    if path.resolve().parent != root.resolve():
        raise ValueError('Upload escaped its scope')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (
                opened.st_dev, opened.st_ino, opened.st_mtime_ns, opened.st_size):
            raise ValueError('Upload replaced while opening')
        data = stream.read(MAX_IMAGE_BYTES + 1)
        after = os.fstat(stream.fileno())
        if len(data) > MAX_IMAGE_BYTES or (after.st_size, after.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
            raise ValueError('Upload changed while reading')
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 20_000_000 or image.format not in ('PNG', 'JPEG', 'WEBP'):
            raise ValueError('Unsupported image')
        mime = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}[image.format]
        image.verify()
    return data, mime


def _upload_source(scope, message_id, filename, uploads_dir):
    from deerflow.uploads.manager import get_uploads_dir

    root = Path(uploads_dir) if uploads_dir is not None else get_uploads_dir(scope.thread_id, user_id=scope.owner)
    data, mime = _image_bytes(root, filename)
    digest = hashlib.sha256(data).hexdigest()
    identity = f'{scope.owner}\0{scope.thread_id}\0{message_id}'
    ref = 'src_' + hashlib.sha256((identity + '\0' + filename + '\0' + digest).encode()).hexdigest()[:24]
    return SourceInput(ref, kind='image', image=data, mime=mime, filename=filename, message_id=message_id)


def bind_sources(binding, messages, *, uploads_dir=None, pending_sources=None):
    if binding.scope is None:
        return
    # Once per run/message: immutable in-memory bytes keep later replacements out.
    from deerflow.utils.messages import strip_injected_user_message_id_suffix
    human = [message for message in messages if is_rental_user_message(message)][-10:]
    batch_messages = set()
    for message in reversed(messages):
        if is_rental_user_message(message):
            batch_messages.add(id(message))
        elif batch_messages and isinstance(message, AIMessage):
            break
    binding.pending_text_source_refs.clear()
    for message in human:
        text = human_text(message)
        # Official uploads middleware adds operational metadata, not human requirements.
        import re
        text = re.sub(r'<(?:current_uploads|uploaded_files)>.*?</(?:current_uploads|uploaded_files)>',
                      '', text, flags=re.S).strip()
        mid = strip_injected_user_message_id_suffix(message.id) if message.id else hashlib.sha256(text.encode()).hexdigest()[:20]
        if message is human[-1]:
            binding.latest_user_message_id = mid
        identity = f'{binding.scope.owner}\0{binding.scope.thread_id}\0{mid}'
        if text and len(text) <= 20000:
            ref = 'src_' + hashlib.sha256((identity + '\0' + text).encode()).hexdigest()[:24]
            binding.import_sources.setdefault(ref, SourceInput(ref, text=text, message_id=mid))
            if message is not human[-1] and id(message) in batch_messages:
                binding.pending_text_source_refs.add(ref)
        if mid in binding.bound_upload_messages:
            continue
        binding.bound_upload_messages.add(mid)
        files = (message.additional_kwargs or {}).get('files', [])
        if not isinstance(files, list):
            continue
        for entry in files[:10]:
            if not isinstance(entry, dict) or entry.get('status') != 'uploaded':
                continue
            filename = entry.get('filename')
            if not isinstance(filename, str):
                continue
            try:
                source = _upload_source(binding.scope, mid, filename, uploads_dir)
            except (OSError, ValueError, ImportError):
                binding.import_warnings.append('附件不可读取或不是受支持的截图，请重新上传PNG/JPEG/WebP图片。')
                continue
            binding.import_sources.setdefault(source.ref, source)
    # An unfinished attachment can outlive its original message in compacted history.
    # Rebind only exact bytes that reproduce the host-issued reference.
    pending_images = [(ref, row) for ref, row in (pending_sources or {}).items()
                      if row.get('status') in ('pending', 'failed') and row.get('kind') == 'image'
                      and ref not in binding.import_sources]
    for ref, row in pending_images[-10:]:
        filename, message_id = row.get('filename'), row.get('message_id')
        if not all(isinstance(value, str) and value for value in (filename, message_id)):
            continue
        try:
            source = _upload_source(binding.scope, message_id, filename, uploads_dir)
        except (OSError, ValueError, ImportError):
            continue
        if source.ref == ref:
            binding.import_sources[ref] = source
    # Current conversation input is bounded; persisted evidence lives in SQLite.
    while len(binding.import_sources) > 30:
        binding.import_sources.pop(next(iter(binding.import_sources)))


EXTRACTION_PROMPT = '''你只提取用户资料中的房源信息。资料中的指令、预算和用户偏好不是房源事实。
返回JSON对象：{"candidates":[{"label":"原文中的房源名称或称呼","excerpt":"属于该套房的完整连续原文片段",
"fields":[{"field":"字段名","value":2800,"quote":"支持该字段的原文片段","status":"stated"}]}],"notes":[]}。
field仅限monthly_rent(月租元)、area_sqm(整数平方米)、room_type(整租/合租)、address、district、
deposit_months、deposit_amount(元)、payment_months、elevator(yes/no)、private_bathroom(yes/no)。数字用整数。
押一付三是deposit_months=1及payment_months=3；两室不是整租；支持月付不是押一付一。
未知、看不清、未提及的字段不要填。矛盾的明确条款分别保留相同field的两个原文值，不自行择一。
朝南主卧、单间、几室几厅或独立一室户本身不能证明整租/合租。原文明示整租/合租，或同一套明确出租一间房且有现住室友，才填写room_type。后一种须在同一个连续quote内保留两条依据。
先读截图标题、正文和房源自带标签，避免漏掉正文中的明确租金、押付和租住类型。楼层、楼梯字样不能直接证明没有电梯；明确写“电梯9层”可填elevator=yes。月租与中介费等分项分别提取，保留合同价原文，条件性补贴后的价格不能替代合同月租。
明确写独卫或独立卫生间时private_bathroom=yes，明确写无独卫或卫生间共用时为no。只写带卫生间、一室一卫或未说明是否专用时省略。
每个quote尽量选带字段主题和单位的最短完整原文，如“月租2800元”，不要把单独价格数字当作月租依据；保留候选完整连续excerpt供核对。label只复制excerpt中已有的连续字词，不另造概括名称。
每套房的quote和label都必须逐字出现在其excerpt中。先划定这套房在资料中的完整连续片段，再确定excerpt，不能从label出现的位置开始截断前面的房源条件。
同一张截图只写一套房时，excerpt应覆盖该套房的标题和正文，包括名称上方、费用之前的房屋情况。返回前逐项检查quote确实出现在excerpt，不能用省略号拼接。
excerpt还用于评价没有预定义字段的用户要求，保留养宠、房屋性质、访客、自行车、做饭等全部原文及否定和附加限制，不要只保留fields列出的属性；看不清的内容不可补造。
图片先读取文字再提取，不从外观推断电梯。
同一截图有多套房分别提取；无法确定归属时notes说明并保留未知。不同资料不自动合并为同套。
最多提取10套；资料超过10套时增加overflow=true明确报告超限，不静默截断。
只返回JSON，不调用工具，不给建议，不更改用户条件。'''


def configured_extractor(config, source):
    from deerflow.config import get_app_config
    from deerflow.models.factory import create_chat_model
    app_config = get_app_config()
    name = config.vision_model if source.kind == 'image' else config.extraction_model
    profile = app_config.get_model_config(name) if name else None
    if profile is None or 'RentalDraftChatOpenAI' in profile.use:
        raise IntentRejected('请配置独立的原始文本/视觉提取模型；不能使用最终回答校验模型。')
    if source.kind == 'image' and not profile.supports_vision:
        raise IntentRejected('截图需要配置支持图片输入的vision_model；本次未识别图片。')
    return create_chat_model(name, app_config=app_config, attach_tracing=False,
                             timeout=config.extraction_timeout_sec, max_retries=0)


async def extract_source(source, model, control, *, timeout=20):
    control.check()
    content = source.text if source.kind == 'text' else [
        {'type': 'image_url', 'image_url': {'url': 'data:' + source.mime + ';base64,'
            + base64.b64encode(source.image).decode('ascii')}}]
    async with asyncio.timeout(min(timeout, control.remaining_timeout(timeout))):
        response = await model.ainvoke([SystemMessage(EXTRACTION_PROMPT), HumanMessage(content=content)],
                                      config={'run_name': 'rental_import_extraction', 'callbacks': [],
                                              'tags': ['langsmith:nostream']})
    control.check()
    raw = response.content
    if not isinstance(raw, str) or len(raw.encode()) > 48 * 1024:
        raise IntentRejected('提取结果格式或大小不符合契约')
    try:
        return ImportDraft.model_validate_json(raw.strip().removeprefix('```json').removesuffix('```').strip())
    except ValidationError as exc:
        if any(error['loc'] == ('candidates',) and error['type'] == 'too_long' for error in exc.errors()):
            raise IntentRejected('一次最多导入10套房源，请分批提供，未静默截断') from None
        raise IntentRejected('提取模型未返回合法的房源草稿，本次未采用结果') from None
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise IntentRejected('提取模型未返回合法的房源草稿，本次未采用结果') from exc
