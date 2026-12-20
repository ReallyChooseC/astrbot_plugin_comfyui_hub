import base64
import json
import re
import time
import uuid
from io import BytesIO
from pathlib import Path
from typing import Optional, Tuple

import aiohttp
from PIL import Image as PILImage
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.message_components import Image as ImageComponent, Reply, Video as VideoComponent
from astrbot.api.star import Context, Star
from astrbot.core import astrbot_config
from astrbot.core.agent.message import UserMessageSegment, TextPart, ImageURLPart

from .comfyui_api import ComfyUIAPI
from .llm_tools import COMPLETION_FEEDBACK_HINT, create_tools
from .image_inputs import load_executor_images
from .qwen_image import QwenImage
from .image_to_text import ImageToText
from .image_to_video import ImageToVideo
from .text_to_image import TextToImage

DRAW_ALIASES = ('draw',)
SD_DRAW_ALIASES = ('draw_sd',)
IMG2VIDEO_ALIASES = ('img2video', '图生视频', '生视频', 'i2v')

# 用户输入图片下载限制
MAX_INPUT_IMAGE_BYTES = 20 * 1024 * 1024
INPUT_IMAGE_TIMEOUT = 30

# Discord/Telegram 单文件上限
PLATFORM_FILE_SIZE_LIMIT = 10 * 1024 * 1024
SIZE_LIMITED_PLATFORMS = ("discord", "telegram")

LLM_VIOLATION_PATTERNS = [
    re.compile(r'\byes\b', re.IGNORECASE),
    re.compile(r'\bviolation\b', re.IGNORECASE),
    re.compile(r'\bnsfw\b', re.IGNORECASE),
]
LLM_VIOLATION_LITERALS = ('违规', '不安全')


def _is_violation(text: str) -> bool:
    """判断 LLM 回复是否表示违规"""
    cleaned = text.strip()
    # 中文 \b 不工作，所以单独处理"是"
    if cleaned in ('是', 'Yes', 'YES'):
        return True
    for pattern in LLM_VIOLATION_PATTERNS:
        if pattern.search(cleaned):
            return True
    return any(literal in cleaned for literal in LLM_VIOLATION_LITERALS)


def _strip_command_prefix(text: str, aliases: tuple) -> str:
    """剥离命令前缀（包含 / 或 # 等可选前缀），未命中则返回原文"""
    for cmd in aliases:
        pattern = rf'^[\s/#]?{re.escape(cmd)}\s+'
        match = re.match(pattern, text, re.IGNORECASE)
        if match:
            return text[match.end():]
        if re.match(rf'^[\s/#]?{re.escape(cmd)}$', text, re.IGNORECASE):
            return ""
    return text


class ComfyUIHub(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        self.default_negative = config.get("default_negative_prompt", "")
        self.default_chain = config.get("default_chain", False)

        plugin_dir = Path(__file__).parent
        data_root = plugin_dir.parent.parent / "plugin_data"
        data_dir = data_root / "astrbot_plugin_comfyui_hub"
        data_dir.mkdir(parents=True, exist_ok=True)

        workflow_dir = data_dir / "workflows"
        workflow_dir.mkdir(exist_ok=True)

        self.temp_dir = data_dir / "temp"
        self.temp_dir.mkdir(exist_ok=True)

        self.block_tags_file = data_dir / "block_tags.json"
        self.output_block_tags_file = data_dir / "output_block_tags.json"
        self.blocked_users_file = data_dir / "blocked_users.json"
        self.censorship_config_file = data_dir / "censorship_config.json"
        self.sent_messages_file = data_dir / "sent_messages.json"
        self._load_block_data()

        server_url = config.get("server_url", "http://127.0.0.1:8188")
        timeout = config.get("timeout", 300)
        self.api = ComfyUIAPI(server_url, timeout)

        self.txt2img = self._init_engine(TextToImage, "enable_txt2img", "sd_workflow", "example_sd_image.json", workflow_dir)
        self.img2txt = self._init_engine(ImageToText, "enable_tagger", "tagger_workflow", "example_tagger.json", workflow_dir)
        self._qwen_engine = self._init_engine(QwenImage, "enable_qwen", "qwen_workflow", "example_qwen_image.json", workflow_dir)
        self._img2video_engine = self._init_engine(
            ImageToVideo, "enable_img2video", "video_workflow", "example_wan_video.json", workflow_dir,
            max_frames=int(config.get("img2video_max_frames", 240)),
        )

        # 输入审查
        self.enable_input_censorship = config.get("enable_input_censorship", True)
        self.input_censorship_use_llm = config.get("input_censorship_use_llm", True)
        self.censorship_prompt = config.get("censorship_prompt", "")
        self.llm_provider_id = config.get("llm_provider_id", "")
        self.admin_bypass_censorship = config.get("admin_bypass_censorship", True)
        self.censorship_failure_mode = config.get("censorship_failure_mode", "fail_open")

        # 输出图片审查
        self.enable_output_censorship = config.get("enable_output_censorship", False)
        self.output_censorship_use_llm = config.get("output_censorship_use_llm", True)
        self.output_censorship_use_tagger = config.get("output_censorship_use_tagger", True)
        self.output_censorship_prompt = config.get("output_censorship_prompt", "")

        # 图生图输入图片审查
        self.enable_img2img_input_censorship = config.get("enable_img2img_input_censorship", False)
        self.img2img_input_censorship_use_llm = config.get("img2img_input_censorship_use_llm", True)

        # 图生图输出图片审查
        self.enable_img2img_output_censorship = config.get("enable_img2img_output_censorship", False)
        self.img2img_output_censorship_use_llm = config.get("img2img_output_censorship_use_llm", True)
        self.img2img_output_censorship_use_tagger = config.get("img2img_output_censorship_use_tagger", True)

        # 白名单
        self.enable_group_whitelist = config.get("enable_group_whitelist", False)
        self.enable_user_whitelist = config.get("enable_user_whitelist", False)
        self.whitelist_groups = {str(g).strip() for g in config.get("whitelist_groups", []) if str(g).strip()}
        self.whitelist_users = {str(u).strip() for u in config.get("whitelist_users", []) if str(u).strip()}
        self.whitelist_admin_bypass = config.get("whitelist_admin_bypass", True)
        self.whitelist_reject_message = config.get(
            "whitelist_reject_message",
            "⚠️ 当前会话未在白名单内，绘图服务暂不可用。",
        )

        self.context.add_llm_tools(*create_tools(self))

    def _init_engine(self, engine, enabled_key, workflow_key, builtin, workflow_dir, **options):
        if not self.config.get(enabled_key, True):
            return None
        filename = self.config.get(workflow_key, "").strip()
        try:
            if filename:
                path = (workflow_dir / filename).resolve()
                if path.parent != workflow_dir.resolve():
                    raise ValueError("自定义工作流必须位于 workflows 目录内")
            else:
                path = Path(__file__).parent / "workflows" / builtin
            return engine(self.api, str(path), **options)
        except (OSError, ValueError) as error:
            logger.error(f"[ComfyUI] {workflow_key} 工作流加载失败：{error}")
            return None

    # ----- 数据加载与持久化 -----

    def _load_block_data(self):
        self.block_tags = set()
        self.output_block_tags = set()
        self.blocked_users = {}
        self.censored_groups = set()
        self.sent_messages = {}
        self.message_cache_ttl = 120

        self._load_json_set(self.output_block_tags_file, "output_block_tags")
        self._load_json_set(self.block_tags_file, "block_tags")

        if self.blocked_users_file.exists():
            try:
                with open(self.blocked_users_file, "r", encoding='utf-8') as f:
                    self.blocked_users = json.load(f)
            except Exception as e:
                logger.error(f"Error loading blocked users: {e}")

        if self.censorship_config_file.exists():
            try:
                with open(self.censorship_config_file, "r", encoding='utf-8') as f:
                    cfg = json.load(f)
                    self.censored_groups = set(cfg.get("groups", []))
            except Exception as e:
                logger.error(f"Error loading censorship config: {e}")

        if self.sent_messages_file.exists():
            try:
                with open(self.sent_messages_file, "r", encoding='utf-8') as f:
                    data = json.load(f)
                    self.sent_messages = {str(k): v for k, v in data.items()}
                    self._cleanup_expired_messages()
            except Exception as e:
                logger.error(f"Error loading sent messages: {e}")

    def _load_json_set(self, path: Path, attr: str):
        if not path.exists():
            return
        try:
            with open(path, "r", encoding='utf-8') as f:
                setattr(self, attr, set(json.load(f)))
        except Exception as e:
            logger.error(f"Error loading {attr}: {e}")

    def _cleanup_expired_messages(self):
        """清理过期的消息ID"""
        current_time = time.time()
        for group_id in list(self.sent_messages.keys()):
            valid_messages = [
                msg_data for msg_data in self.sent_messages[group_id]
                if isinstance(msg_data, dict) and
                current_time - msg_data.get('timestamp', 0) <= self.message_cache_ttl
            ]
            self.sent_messages[group_id] = valid_messages
            if not valid_messages:
                del self.sent_messages[group_id]

    @staticmethod
    def _atomic_write_json(path: Path, payload):
        try:
            tmp = path.with_suffix(path.suffix + ".tmp")
            with open(tmp, "w", encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False)
            tmp.replace(path)
        except Exception as e:
            logger.error(f"Error saving {path.name}: {e}")

    def _save_block_tags(self):
        self._atomic_write_json(self.block_tags_file, list(self.block_tags))

    def _save_output_block_tags(self):
        self._atomic_write_json(self.output_block_tags_file, list(self.output_block_tags))

    def _save_blocked_users(self):
        self._atomic_write_json(self.blocked_users_file, self.blocked_users)

    def _save_censorship(self):
        self._atomic_write_json(self.censorship_config_file, {"groups": list(self.censored_groups)})

    def _save_sent_messages(self):
        self._cleanup_expired_messages()
        self._atomic_write_json(self.sent_messages_file, self.sent_messages)

    # ----- 消息发送 -----

    async def _send_text_message(self, event: AstrMessageEvent, message: str) -> Optional[str]:
        """发送文字消息并记录消息ID"""
        result = await self._call_send_api(event, message)
        return self._extract_and_record_message(result, event)

    @staticmethod
    async def _image_segment(image: ImageComponent, *, use_service: bool = True) -> dict:
        base = astrbot_config.get("callback_api_base")
        if use_service and base:
            try:
                url = await image.register_to_file_service()
                # 部分 AstrBot 版本会在回调地址末尾再拼接一个斜杠。
                if base.endswith("/") and url.startswith(base + "/"):
                    url = base.rstrip("/") + url[len(base):]
                return {"type": "image", "data": {"file": url}}
            except Exception as exc:
                logger.warning(f"[ComfyUI] 图片注册失败，改用 Base64 ({type(exc).__name__})")
        data = await image.convert_to_base64()
        return {"type": "image", "data": {"file": f"base64://{data}"}}

    async def _send_image_message(self, event: AstrMessageEvent, image_file: Path, chain: bool = False) -> Optional[str]:
        # 使用绝对路径，避免旧版 AstrBot 对含空格的 file URI 解码不一致。
        image = ImageComponent(file=str(image_file.resolve()))
        return await self._send_onebot_media(event, image, chain)

    async def _send_video_message(self, event: AstrMessageEvent, path: Path):
        # 旧版 fromFileSystem 直接拼接路径，文件名中的 # 会被解析为 URI 片段。
        video = VideoComponent(file=path.resolve().as_uri())
        return await self._send_onebot_media(event, video)

    async def _send_onebot_media(self, event, media, chain=False):
        """使用 AstrBot 的文件服务和组件，保留 OneBot 返回的消息 ID 供撤回。"""
        from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable

        is_image = isinstance(media, ImageComponent)
        group_id = event.get_group_id()
        forward = bool(is_image and group_id and chain)
        segment = await self._image_segment(media) if is_image else await media.to_dict()
        try:
            if forward:
                result = await event.bot.api.call_action(
                    "send_group_forward_msg",
                    group_id=int(group_id),
                    messages=[{"type": "node", "data": {
                        "user_id": int(event.get_sender_id()),
                        "nickname": "ComfyUI",
                        "content": [segment],
                    }}],
                )
            else:
                result = await self._call_send_api(event, [segment])
        except (ActionFailed, ApiNotAvailable) as exc:
            # 只在 OneBot 明确拒绝后重试一次。网络超时时消息可能已经发出。
            details = exc.result if isinstance(exc, ActionFailed) else {}
            reason = " ".join(str(details.get(k, "")) for k in ("message", "wording", "msg"))
            remote = segment["data"]["file"].startswith(("http://", "https://"))
            if remote and re.search(r"下载(?:文件|图片|视频)?失败|无法下载|failed to download|download failed", reason, re.I):
                if is_image:
                    logger.warning("[ComfyUI] OneBot 下载失败，改用 Base64 发送图片")
                    segment = await self._image_segment(media, use_service=False)
                else:
                    logger.warning("[ComfyUI] OneBot 下载失败，改用本地路径发送视频")
                    segment = {"type": "video", "data": {"file": media.file}}
            elif forward:
                logger.warning("[ComfyUI] 合并转发失败，改为普通图片消息")
                # 文件服务链接默认只能读取一次。
                segment = await self._image_segment(media)
            else:
                raise
            result = await self._call_send_api(event, [segment])
        return self._extract_and_record_message(result, event)

    async def _call_send_api(self, event: AstrMessageEvent, message):
        """调用发送消息 API"""
        if event.get_platform_name() != "aiocqhttp":
            return None

        group_id = event.get_group_id()
        user_id = event.get_sender_id()

        if group_id:
            return await event.bot.api.call_action(
                "send_group_msg",
                group_id=int(group_id),
                message=message,
            )
        if user_id:
            return await event.bot.api.call_action(
                "send_private_msg",
                user_id=int(user_id),
                message=message,
            )
        return None

    def _extract_and_record_message(self, result, event: AstrMessageEvent) -> Optional[str]:
        """从API返回结果中提取并记录消息ID"""
        message_id = None

        if result:
            if isinstance(result, dict):
                data = result.get('data')
                if isinstance(data, dict):
                    message_id = data.get('message_id')
                elif data:
                    message_id = str(data)
                elif 'message_id' in result:
                    message_id = result['message_id']
            elif isinstance(result, (int, str)):
                message_id = str(result)

        if message_id:
            key = str(event.get_group_id()) if event.get_group_id() else str(event.get_sender_id())
            self.sent_messages.setdefault(key, []).append({
                'message_id': str(message_id),
                'timestamp': time.time(),
                'user_id': str(event.get_sender_id()),
            })
            self._save_sent_messages()

        return message_id

    # ----- 审查 -----

    def _on_censorship_error(self, scope: str, error: Exception) -> Tuple[bool, str]:
        """统一处理审查链路异常，按 censorship_failure_mode 决定放行或拦截"""
        logger.error(f"[{scope}] 审查异常: {error}")
        if self.censorship_failure_mode == "fail_closed":
            return False, "⚠️ 审查服务暂不可用，请稍后再试。"
        return True, f"审查出错: {error}"

    async def _check_safety_with_llm(self, event: AstrMessageEvent, text: str) -> Tuple[bool, str]:
        """使用 AstrBot 内置 LLM 检查文本安全（用于输入审查）"""
        try:
            if not self.input_censorship_use_llm:
                return True, "LLM Disabled"

            provider_id = self.llm_provider_id
            if not provider_id:
                umo = event.unified_msg_origin
                provider_id = await self.context.get_current_chat_provider_id(umo=umo)
                if not provider_id:
                    raise RuntimeError("未配置可用的审查提供商")

            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=text,
                system_prompt=self.censorship_prompt,
            )

            if not llm_resp or not llm_resp.completion_text:
                raise RuntimeError("审查提供商未返回有效结果")

            result = llm_resp.completion_text.strip()
            logger.info(f"[输入审查] LLM原始响应: {result}")

            violation = _is_violation(result)
            logger.info(f"[输入审查] 判定结果: {'违规' if violation else '通过'}")

            if violation:
                return False, "AI审查拦截"
            return True, ""

        except Exception as e:
            return self._on_censorship_error("输入审查", e)

    async def _check_image_safety_with_llm(self, event: AstrMessageEvent, image_data: bytes,
                                           is_img2img_input: bool = False) -> Tuple[bool, str]:
        """使用多模态 LLM 检查图片安全"""
        try:
            provider_id = self.llm_provider_id
            if not provider_id:
                umo = event.unified_msg_origin
                provider_id = await self.context.get_current_chat_provider_id(umo=umo)
                if not provider_id:
                    raise RuntimeError("未配置可用的审查提供商")

            image_base64 = base64.b64encode(image_data).decode('utf-8')
            try:
                img = PILImage.open(BytesIO(image_data))
                mime_type = f"image/{img.format.lower()}"
            except Exception:
                mime_type = "image/png"
            image_url = f"data:{mime_type};base64,{image_base64}"

            check_type = "图生图输入" if is_img2img_input else "输出"
            user_msg = UserMessageSegment(content=[
                TextPart(text="请审查这张图片是否包含违规内容。"),
                ImageURLPart(image_url=ImageURLPart.ImageURL(url=image_url)),
            ])

            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                contexts=[user_msg],
                system_prompt=self.output_censorship_prompt,
            )

            if not llm_resp or not llm_resp.completion_text:
                raise RuntimeError("审查提供商未返回有效结果")

            result = llm_resp.completion_text.strip()
            logger.info(f"[{check_type}审查] 多模态LLM原始响应: {result}")

            violation = _is_violation(result)
            logger.info(f"[{check_type}审查] 判定结果: {'违规' if violation else '通过'}")

            if violation:
                return False, "AI审查拦截"
            return True, ""

        except Exception as e:
            return self._on_censorship_error("图片审查", e)

    def _resolve_output_censor_options(self, check_type: str) -> tuple:
        """根据 check_type 选择对应的输出审查开关"""
        if check_type == "文生图":
            return (
                self.enable_output_censorship,
                self.output_censorship_use_llm,
                self.output_censorship_use_tagger,
            )
        return (
            self.enable_img2img_output_censorship,
            self.img2img_output_censorship_use_llm,
            self.img2img_output_censorship_use_tagger,
        )

    async def _check_output_censorship(self, event: AstrMessageEvent, image_data: bytes,
                                       check_type: str = "文生图") -> Tuple[bool, str]:
        """统一的输出图片审查"""
        group_id = event.get_group_id()
        is_censorship_enabled = group_id and group_id in self.censored_groups

        is_admin = event.is_admin()
        should_bypass_censorship = is_admin and self.admin_bypass_censorship

        enable, use_llm, use_tagger = self._resolve_output_censor_options(check_type)

        if not (is_censorship_enabled and not should_bypass_censorship and enable):
            logger.info(f"[{check_type}] 未开启输出审查或已绕过")
            return True, ""

        if use_tagger and self.img2txt:
            tags_text = await self.img2txt.generate(image_data)
            if tags_text:
                logger.info(f"[{check_type}] 输出图片标签: {tags_text}")
                is_safe_simple, reason_simple = self._check_simple_tags(tags_text)
                if not is_safe_simple:
                    logger.info(f"[{check_type}] 输出图片关键词审查拦截: {reason_simple}")
                    return False, f"⚠️ 生成的图片{reason_simple}，已被审查系统拒绝。"
            else:
                logger.info(f"[{check_type}] Tagger 未返回标签，跳过 tagger 审查")
        elif use_tagger and not self.img2txt:
            logger.info(f"[{check_type}] Tagger 不可用，跳过 tagger 审查")

        if use_llm:
            is_safe, _ = await self._check_image_safety_with_llm(event, image_data, is_img2img_input=False)
            if not is_safe:
                logger.info(f"[{check_type}] 输出图片多模态LLM审查拦截")
                return False, "⚠️ 生成的图片包含敏感内容，已被AI审查系统拒绝。"

        logger.info(f"[{check_type}] 输出图片审查通过")
        return True, ""

    async def _check_img2img_input_censorship(self, event: AstrMessageEvent,
                                              image_data: bytes) -> Tuple[bool, str]:
        """图生图输入图片审查（多模态LLM）"""
        group_id = event.get_group_id()
        is_censorship_enabled = group_id and group_id in self.censored_groups
        is_admin = event.is_admin()
        should_bypass_censorship = is_admin and self.admin_bypass_censorship

        if not (is_censorship_enabled and not should_bypass_censorship and self.enable_img2img_input_censorship):
            logger.info("[图生图] 未开启输入图片审查或已绕过")
            return True, ""

        if self.img2img_input_censorship_use_llm:
            is_safe, _ = await self._check_image_safety_with_llm(event, image_data, is_img2img_input=True)
            if not is_safe:
                logger.info("[图生图] 输入图片多模态LLM审查拦截")
                return False, "⚠️ 您输入的图片包含敏感内容，已被AI审查系统拒绝。"

        logger.info("[图生图] 输入图片审查通过")
        return True, ""

    async def _run_input_text_censorship(self, event: AstrMessageEvent, positive: str) -> Tuple[Optional[str], Optional[str]]:
        """对正面提示词跑一遍（封禁检查 + block tag + LLM）输入审查

        Returns:
            (positive_or_None, message_or_None):
              - positive_or_None: 通过则返回（可能附加 sfw 后缀的）正面提示词；不通过返回 None
              - message_or_None: 不通过时的提示文本
        """
        user_id = event.get_sender_id()
        current_time = time.time()

        # 封禁期检查
        if user_id in self.blocked_users:
            expire_time = self.blocked_users[user_id]
            if current_time < expire_time:
                remaining = int(expire_time - current_time)
                return None, f"由于触发违规词，您已被禁止使用绘图功能。剩余时间: {remaining} 秒。"
            del self.blocked_users[user_id]
            self._save_blocked_users()

        group_id = event.get_group_id()
        is_censorship_enabled = group_id and group_id in self.censored_groups
        is_admin = event.is_admin()
        should_bypass_censorship = is_admin and self.admin_bypass_censorship

        if not (is_censorship_enabled and not should_bypass_censorship and self.enable_input_censorship):
            return positive, None

        # 本地 block tag
        for tag in self.block_tags:
            if tag.lower() in positive.lower():
                self.blocked_users[user_id] = current_time + 120
                self._save_blocked_users()
                return None, f"⚠️ 违规：检测到敏感词 '{tag}'。您将被禁服务 2 分钟。"

        # LLM 审查
        if self.input_censorship_use_llm:
            is_safe, _ = await self._check_safety_with_llm(event, positive)
            if not is_safe:
                self.blocked_users[user_id] = current_time + 120
                self._save_blocked_users()
                logger.info("LLM 审查拦截")
                return None, "⚠️ 您的请求包含敏感内容，已被AI审查系统拒绝。您将被禁服务 2 分钟。"

        # 自动追加 sfw
        if "sfw" not in positive.lower() and "safe" not in positive.lower():
            positive = (positive + ", sfw, safe for work").strip(", ")
        return positive, None

    def _check_simple_tags(self, tags_text: str) -> tuple:
        """精确匹配 tag token，避免子串误命中（man → woman/human）"""
        tags = [tag.strip().lower() for tag in tags_text.split(',')]
        block_lower = {kw.lower() for kw in self.output_block_tags}
        for tag in tags:
            tokens = re.split(r'[\s_]+', tag)
            for keyword in block_lower:
                # 允许 keyword 自身含空格/下划线，作为整体匹配
                kw_tokens = re.split(r'[\s_]+', keyword) if (' ' in keyword or '_' in keyword) else None
                if kw_tokens:
                    # 子序列匹配
                    n = len(kw_tokens)
                    for i in range(len(tokens) - n + 1):
                        if tokens[i:i + n] == kw_tokens:
                            return False, f"检测到敏感内容 '{keyword}'"
                elif keyword in tokens:
                    return False, f"检测到敏感内容 '{keyword}'"
        return True, ""

    # ----- 参数解析 -----

    def _parse_params(self, text: str, default_negative: Optional[str] = None) -> tuple:
        """解析用户输入的参数"""
        params = {
            'positive': '',
            'negative': self.default_negative if default_negative is None else default_negative,
            'chain': self.default_chain,
            'width': None,
            'height': None,
            'scale': None,
        }

        chain_pattern = r'(?:chain|转发|合并转发)\s*[:=]?\s*(true|false|是|否|开|关)'
        m = re.search(chain_pattern, text, re.IGNORECASE)
        if m:
            params['chain'] = m.group(1).lower() in ['true', '是', '开']
            text = re.sub(chain_pattern, '', text, flags=re.IGNORECASE).strip()

        scale_pattern = r'(?:scale|倍率|超分|放大)\s*[:=]?\s*(\d+(?:\.\d+)?)'
        m = re.search(scale_pattern, text, re.IGNORECASE)
        if m:
            params['scale'] = float(m.group(1))
            text = re.sub(scale_pattern, '', text, flags=re.IGNORECASE).strip()

        width_pattern = r'(?:\s+|^)(?:宽|宽度|w|width|x)\s*[:=]?\s*(\d+)'
        m = re.search(width_pattern, text, re.IGNORECASE)
        if m:
            params['width'] = int(m.group(1))
            text = re.sub(width_pattern, '', text, flags=re.IGNORECASE).strip()

        height_pattern = r'(?:\s+|^)(?:高|高度|h|height|y)\s*[:=]?\s*(\d+)'
        m = re.search(height_pattern, text, re.IGNORECASE)
        if m:
            params['height'] = int(m.group(1))
            text = re.sub(height_pattern, '', text, flags=re.IGNORECASE).strip()

        positive_aliases = r'(?:正面|正向|正面提示词|正向提示词)'
        negative_aliases = r'(?:负面|反向|负面提示词|反向提示词)'
        new_format_pattern = (
            rf'({positive_aliases})\s*[:=]?\s*[\[{{]([^\]}}]+?)[\]}}]'
            rf'|({negative_aliases})\s*[:=]?\s*[\[{{]([^\]}}]+?)[\]}}]'
        )
        matches = list(re.finditer(new_format_pattern, text, re.IGNORECASE))

        if matches:
            for match in matches:
                if match.group(1):
                    params['positive'] = match.group(2).strip()
                elif match.group(3):
                    params['negative'] = match.group(4).strip()

            if not params['positive']:
                remaining = re.sub(new_format_pattern, '', text, flags=re.IGNORECASE).strip()
                if remaining:
                    params['positive'] = remaining
        else:
            parts = text.split('|')
            params['positive'] = parts[0].strip()
            if len(parts) > 1:
                params['negative'] = parts[1].strip()

        return (params['positive'], params['negative'], params['chain'],
                params['width'], params['height'], params['scale'])

    # ----- 队列回调工厂 -----

    def _make_queue_callbacks(self, event: AstrMessageEvent, generating_msg: str, notify: bool = True):
        if not notify:
            return None, None
        async def on_queue_wait(running_count: int, pending_count: int, waited: float):
            await self._send_text_message(
                event,
                f"仍在排队等待中...（前面还有 {pending_count} 个任务）",
            )

        async def on_submitted(prompt_id: str, queue_position: int, tasks_ahead: int):
            if queue_position > 0:
                await self._send_text_message(
                    event,
                    f"已提交，队列第 {queue_position} 位（前方 {tasks_ahead} 个任务）",
                )
            else:
                await self._send_text_message(event, generating_msg)

        return on_queue_wait, on_submitted

    # ----- 图片下载 / 压缩 -----

    @staticmethod
    async def _get_image_data(image_component) -> Optional[bytes]:
        """从 Image 组件获取图片数据，带超时和大小限制"""
        try:
            if hasattr(image_component, 'url') and image_component.url:
                timeout = aiohttp.ClientTimeout(total=INPUT_IMAGE_TIMEOUT)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(image_component.url) as resp:
                        if resp.status != 200:
                            return None
                        # 通过 Content-Length 提前拒绝
                        content_length = resp.headers.get("Content-Length")
                        if content_length and int(content_length) > MAX_INPUT_IMAGE_BYTES:
                            logger.error(
                                f"图片过大 ({content_length} 字节)，拒绝下载"
                            )
                            return None
                        # 按 chunk 累加，超过限制中断
                        buffer = bytearray()
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            buffer.extend(chunk)
                            if len(buffer) > MAX_INPUT_IMAGE_BYTES:
                                logger.error(
                                    f"图片下载超过 {MAX_INPUT_IMAGE_BYTES} 字节限制，已中断"
                                )
                                return None
                        return bytes(buffer)
        except Exception as e:
            logger.error(f"通过URL获取图片失败: {e}")

        try:
            if hasattr(image_component, 'convert_to_file_path') and callable(image_component.convert_to_file_path):
                file_path = await image_component.convert_to_file_path()
                if file_path and Path(file_path).exists():
                    if Path(file_path).stat().st_size > MAX_INPUT_IMAGE_BYTES:
                        logger.error("本地图片文件过大，拒绝读取")
                        return None
                    with open(file_path, 'rb') as f:
                        return f.read()
        except Exception as e:
            logger.error(f"通过文件路径获取图片失败: {e}")

        return None

    def _maybe_compress_for_platform(self, image_data: bytes, platform_name: str) -> Tuple[Path, Optional[str]]:
        """对超大图片做平台限制下的压缩，返回 (临时文件路径, 警告信息或 None)"""
        temp_file = self.temp_dir / f"{uuid.uuid4().hex}.png"
        with open(temp_file, "wb") as f:
            f.write(image_data)

        if platform_name not in SIZE_LIMITED_PLATFORMS:
            return temp_file, None

        file_size = len(image_data)
        if file_size <= PLATFORM_FILE_SIZE_LIMIT:
            return temp_file, None

        size_mb = file_size / (1024 * 1024)
        logger.info(f"图片大小 {size_mb:.1f}MB 超过限制，尝试压缩...")

        try:
            img = PILImage.open(BytesIO(image_data))
        except Exception as e:
            logger.error(f"图片压缩失败: {e}")
            return temp_file, f"⚠️ 警告：生成的图片为 {size_mb:.1f}MB，超过平台默认 10MB 限制，压缩失败"

        # 依次尝试 WebP90 → AVIF85 → WebP 80/70/60/50
        attempts = [
            ('WEBP', 90, '.webp'),
            ('AVIF', 85, '.avif'),
            ('WEBP', 80, '.webp'),
            ('WEBP', 70, '.webp'),
            ('WEBP', 60, '.webp'),
            ('WEBP', 50, '.webp'),
        ]
        for fmt, quality, ext in attempts:
            try:
                buffer = BytesIO()
                img.save(buffer, format=fmt, quality=quality)
                if buffer.tell() <= PLATFORM_FILE_SIZE_LIMIT:
                    new_temp = temp_file.with_suffix(ext)
                    with open(new_temp, "wb") as f:
                        f.write(buffer.getvalue())
                    final_mb = buffer.tell() / (1024 * 1024)
                    logger.info(f"成功压缩为 {fmt}（quality={quality}），大小 {final_mb:.1f}MB")
                    return new_temp, None
            except Exception as e:
                logger.error(f"{fmt}(quality={quality}) 压缩失败: {e}")
                continue

        return temp_file, f"⚠️ 警告：原图 {size_mb:.1f}MB，压缩后仍超过 10MB 限制，可能无法发送"

    # ----- 子命令分发（管理员） -----

    async def _handle_admin_subcommand(self, event: AstrMessageEvent, text: str):
        """处理 #draw $xxx 形式的管理员子命令，返回 (handled, message_or_None)"""
        if not text.startswith('$'):
            return False, None
        if not event.is_admin():
            return True, "❌ 仅管理员可执行此操作。"

        if text.startswith('$enable_censorship'):
            group_id = event.get_group_id()
            if not group_id:
                return True, "⚠️ 此命令仅支持在群组中使用。"
            self.censored_groups.add(group_id)
            self._save_censorship()
            return True, "✅ 已在当前群组开启审查功能。"

        if text.startswith('$disable_censorship'):
            group_id = event.get_group_id()
            if not group_id:
                return True, "⚠️ 此命令仅支持在群组中使用。"
            if group_id in self.censored_groups:
                self.censored_groups.remove(group_id)
                self._save_censorship()
            return True, "✅ 已在当前群组关闭审查功能。"

        if text.startswith('$add_block_tag'):
            tags_part = text[len('$add_block_tag'):].strip()
            new_tags = self._parse_tag_list(tags_part)
            if not new_tags:
                return True, "用法: #draw $add_block_tag tag1,tag2 或 [tag1] [tag2]"
            self.block_tags.update(new_tags)
            self._save_block_tags()
            return True, f"✅ 已成功添加违规词: {', '.join(new_tags)}"

        if text.startswith('$add_output_block_tag'):
            tags_part = text[len('$add_output_block_tag'):].strip()
            new_tags = self._parse_tag_list(tags_part)
            if not new_tags:
                return True, "用法: #draw $add_output_block_tag tag1,tag2"
            self.output_block_tags.update(new_tags)
            self._save_output_block_tags()
            return True, f"✅ 已添加输出违规词: {', '.join(new_tags)}"

        if text.startswith('$remove_output_block_tag'):
            tags_part = text[len('$remove_output_block_tag'):].strip()
            rem_tags = self._parse_tag_list(tags_part)
            if not rem_tags:
                return True, "用法: #draw $remove_output_block_tag tag1,tag2"
            removed = [t for t in rem_tags if t in self.output_block_tags]
            self.output_block_tags -= set(rem_tags)
            self._save_output_block_tags()
            if removed:
                return True, f"✅ 已移除输出违规词: {', '.join(removed)}"
            return True, "⚠️ 未找到指定的输出违规词"

        if text.startswith('$remove_block_tag'):
            tags_part = text[len('$remove_block_tag'):].strip()
            rem_tags = self._parse_tag_list(tags_part)
            if not rem_tags:
                return True, "用法: #draw $remove_block_tag tag1,tag2 或 [tag1] [tag2]"
            removed = []
            for t in rem_tags:
                if t in self.block_tags:
                    self.block_tags.remove(t)
                    removed.append(t)
            self._save_block_tags()
            if removed:
                return True, f"✅ 已成功移除违规词: {', '.join(removed)}"
            return True, "⚠️ 未找到指定的违规词。"

        return False, None

    @staticmethod
    def _parse_tag_list(tags_part: str) -> list:
        raw_tags = re.split(r',|\[|\]', tags_part)
        return [t.strip() for t in raw_tags if t.strip()]

    # ----- 白名单 -----

    def _check_whitelist(self, event: AstrMessageEvent) -> Tuple[bool, Optional[str]]:
        """检查会话是否在白名单内。

        群聊白名单与私聊白名单分别由 enable_group_whitelist / enable_user_whitelist 控制。
        当对应开关开启时，列表为空相当于禁用该类型会话；开关关闭则不限制该类型会话。

        Returns:
            (passed, reject_message): 通过返回 (True, None)；不通过返回 (False, message_or_None)，
            message 为 None 表示静默忽略
        """
        if self.whitelist_admin_bypass and event.is_admin():
            return True, None

        group_id = event.get_group_id()
        if group_id:
            if self.enable_group_whitelist and str(group_id) not in self.whitelist_groups:
                msg = self.whitelist_reject_message.strip() if self.whitelist_reject_message else ""
                return False, msg or None
            return True, None

        if self.enable_user_whitelist:
            user_id = event.get_sender_id()
            if not user_id or str(user_id) not in self.whitelist_users:
                msg = self.whitelist_reject_message.strip() if self.whitelist_reject_message else ""
                return False, msg or None
        return True, None

    # ----- 提取消息中的图片 -----

    async def _collect_images_from_event(self, event: AstrMessageEvent, take_first_only: bool = False, image_indices=None, image_paths=None) -> list:
        """读取消息图片或代码执行器产物，序号从 1 开始。"""
        if image_paths and not image_indices:
            return await load_executor_images(self.context, event, image_paths, self.temp_dir,
                                              MAX_INPUT_IMAGE_BYTES, INPUT_IMAGE_TIMEOUT)
        components = []
        for message in event.get_messages():
            chain = message.chain if isinstance(message, Reply) and message.chain else [message]
            components.extend(item for item in chain if isinstance(item, ImageComponent))
        if image_indices:
            selected = []
            for index in image_indices:
                if isinstance(index, bool) or not isinstance(index, (int, float)) or not 1 <= index <= len(components) or int(index) != index:
                    raise ValueError(f"图片序号无效：当前消息及引用消息共有 {len(components)} 张图，序号从 1 开始")
                selected.append(components[int(index) - 1])
            components = selected
        if take_first_only:
            components = components[:1]
        images = []
        for component in components:
            data = await self._get_image_data(component)
            if not data:
                raise ValueError(f"第 {len(images) + 1} 张图片读取失败，请重试")
            images.append(data)
        if image_paths:
            images.extend(await load_executor_images(self.context, event, image_paths, self.temp_dir,
                                                     MAX_INPUT_IMAGE_BYTES, INPUT_IMAGE_TIMEOUT))
        return images

    async def _generate_image(self, event, backend, prompt, negative=None, width=None, height=None,
                              scale=None, mode="generate", image_indices=None, image_paths=None, notify_progress=True):
        engine = self.txt2img if backend == "sd" else self._qwen_engine
        if engine is None:
            return None, "绘图功能未开启或工作流加载失败"
        passed, reject_msg = self._check_whitelist(event)
        if not passed:
            return None, reject_msg
        if not prompt.strip():
            return None, "请输入提示词"
        images = []
        try:
            if backend == "qwen" and mode != "generate":
                images = await self._collect_images_from_event(event, image_indices=image_indices, image_paths=image_paths)
                if mode == "edit" and not images:
                    return None, "编辑需要图片，请在当前消息附图或回复包含图片的消息"
                if len(images) > engine.MAX_REFERENCE_IMAGES:
                    return None, f"当前 ComfyUI 节点最多接收 {engine.MAX_REFERENCE_IMAGES} 张参考图"
            for image in images:
                safe, message = await self._check_img2img_input_censorship(event, image)
                if not safe:
                    return None, message
            prompt, message = await self._run_input_text_censorship(event, prompt)
            if prompt is None:
                return None, message or "已被审查系统拒绝"
            if negative is None:
                negative = self.default_negative if backend == "sd" else ""
            on_wait, on_submitted = self._make_queue_callbacks(event, "正在编辑图片..." if images else "正在生成图片...", notify=notify_progress)
            kwargs = dict(width=width, height=height, scale=scale, max_wait=self.api.timeout,
                          on_wait_callback=on_wait, on_submitted_callback=on_submitted)
            if backend == "qwen":
                kwargs["image_data_list"] = images
            data = await engine.generate(prompt, negative, **kwargs)
        except ValueError as error:
            return None, str(error)
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.error(f"[ComfyUI] 绘图连接失败：{error}")
            return None, "ComfyUI 连接失败，请稍后重试"
        if not data:
            return None, "生成失败，请检查 ComfyUI 日志"
        safe, message = await self._check_output_censorship(event, data, "文生图" if backend == "sd" else "Qwen")
        return (data, None) if safe else (None, message)

    async def _generate_video(self, event, prompt="", negative="", image_index=None, fps=None, length=None, image_path=None, notify_progress=True):
        if self._img2video_engine is None:
            return None, "图生视频功能未开启或工作流加载失败"
        passed, reject_msg = self._check_whitelist(event)
        if not passed:
            return None, reject_msg
        try:
            images = await self._collect_images_from_event(event, take_first_only=True,
                image_indices=[image_index] if image_index is not None and not image_path else None,
                image_paths=[image_path] if image_path else None)
            if not images:
                return None, "图生视频需要图片，请在当前消息附图或回复包含图片的消息"
            safe, message = await self._check_img2img_input_censorship(event, images[0])
            if not safe:
                return None, message
            prompt, message = await self._run_input_text_censorship(event, prompt)
            if prompt is None:
                return None, message or "已被审查系统拒绝"
            on_wait, on_submitted = self._make_queue_callbacks(event, "正在生成视频...", notify=notify_progress)
            data = await self._img2video_engine.generate(images[0], prompt, negative, fps=fps, length=length,
                max_wait=self.api.timeout, on_wait_callback=on_wait, on_submitted_callback=on_submitted)
        except ValueError as error:
            return None, str(error)
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.error(f"[ComfyUI] 视频连接失败：{error}")
            return None, "ComfyUI 连接失败，请稍后重试"
        return (data, None) if data else (None, "生成失败，请检查 ComfyUI 日志")

    async def _get_image_tags(self, event, image_index=None, image_path=None, notify_progress=True):
        if self.img2txt is None:
            return None, "Tagger 功能未开启或工作流加载失败"
        passed, reject_msg = self._check_whitelist(event)
        if not passed:
            return None, reject_msg
        try:
            images = await self._collect_images_from_event(event, take_first_only=True,
                image_indices=[image_index] if image_index is not None and not image_path else None,
                image_paths=[image_path] if image_path else None)
            if not images:
                return None, "提取标签需要图片，请在当前消息附图或回复包含图片的消息"
            on_wait, on_submitted = self._make_queue_callbacks(event, "正在识别图片标签...", notify=notify_progress)
            text = await self.img2txt.generate(images[0], max_wait=self.api.timeout,
                on_wait_callback=on_wait, on_submitted_callback=on_submitted)
        except ValueError as error:
            return None, str(error)
        except (aiohttp.ClientError, TimeoutError) as error:
            logger.error(f"[ComfyUI] Tagger 连接失败：{error}")
            return None, "ComfyUI 连接失败，请稍后重试"
        return (text.replace("_", " "), None) if text else (None, "标签识别失败，请检查 ComfyUI 日志")

    # ----- 命令：文生图 -----

    @filter.command("draw_sd")
    async def draw_sd(self, event: AstrMessageEvent):
        """SD 动漫文生图。"""
        passed, reject_msg = self._check_whitelist(event)
        if not passed:
            if reject_msg:
                yield event.plain_result(reject_msg)
            return
        text = _strip_command_prefix(event.message_str.strip(), SD_DRAW_ALIASES)
        handled, message = await self._handle_admin_subcommand(event, text)
        if handled:
            if message:
                yield event.plain_result(message)
            return
        positive, negative, chain, width, height, scale = self._parse_params(text)
        data, error = await self._generate_image(event, "sd", positive, negative, width, height, scale)
        if data is None:
            if error:
                yield event.plain_result(error)
            return
        path, warn = self._maybe_compress_for_platform(data, event.get_platform_name())
        if warn:
            yield event.plain_result(warn)
        if event.get_platform_name() == "aiocqhttp":
            await self._send_image_message(event, path, chain)
        else:
            yield event.image_result(str(path))
        event.stop_event()

    # ----- 命令：撤回 -----

    @filter.command("delete", alias={'撤回', 'recall'})
    async def delete_msg(self, event: AstrMessageEvent):
        """引用撤回绘图功能输出的消息"""
        chain = event.get_messages()
        if not chain:
            return

        first_seg = chain[0] if len(chain) > 0 else None
        if not first_seg:
            return

        if event.get_platform_name() != "aiocqhttp":
            yield event.plain_result("❌ 此功能仅支持 aiocqhttp 平台")
            return

        if not isinstance(first_seg, Reply):
            yield event.plain_result("❌ 请引用要撤回的绘图消息")
            return

        target_msg_id = str(first_seg.id)
        group_id = event.get_group_id()
        sender_id = event.get_sender_id()
        current_time = time.time()
        is_admin = event.is_admin()

        cache_key = str(group_id) if group_id else str(sender_id) if sender_id else None
        is_valid_message = is_admin
        matched_record = None

        if not is_admin and cache_key:
            sent_msgs = self.sent_messages.get(cache_key, [])
            valid_msgs = []
            for msg_data in sent_msgs:
                if not isinstance(msg_data, dict):
                    continue
                if current_time - msg_data.get('timestamp', 0) > self.message_cache_ttl:
                    continue
                valid_msgs.append(msg_data)
                if msg_data.get('message_id') == target_msg_id:
                    is_valid_message = True
                    matched_record = msg_data
            self.sent_messages[cache_key] = valid_msgs

        if not is_valid_message:
            return

        try:
            await event.bot.delete_msg(message_id=int(target_msg_id))
            if matched_record is not None and cache_key:
                try:
                    self.sent_messages[cache_key].remove(matched_record)
                except ValueError:
                    pass
                self._save_sent_messages()
            event.stop_event()
        except Exception as e:
            logger.error(f"撤回失败: {e}")

    # ----- 命令：图片标签识别 -----

    @filter.command("tagger", alias={'tag', '标签'})
    async def tagger(self, event: AstrMessageEvent):
        text, error = await self._get_image_tags(event)
        if text is None:
            if error:
                yield event.plain_result(error)
            return
        yield event.plain_result(f"【标签】\n{text}")
        event.stop_event()

    # ----- 命令：Qwen 生成与编辑 -----

    @filter.command("draw")
    async def draw(self, event: AstrMessageEvent):
        """无图生成，有图按顺序作为 Qwen 2.1 参考图。"""
        passed, reject_msg = self._check_whitelist(event)
        if not passed:
            if reject_msg:
                yield event.plain_result(reject_msg)
            return
        text = _strip_command_prefix(event.message_str.strip(), DRAW_ALIASES)
        handled, message = await self._handle_admin_subcommand(event, text)
        if handled:
            if message:
                yield event.plain_result(message)
            return
        positive, negative, chain, width, height, scale = self._parse_params(text, default_negative="")
        data, error = await self._generate_image(event, "qwen", positive, negative, width, height, scale, mode="auto")
        if data is None:
            if error:
                yield event.plain_result(error)
            return
        path, warn = self._maybe_compress_for_platform(data, event.get_platform_name())
        if warn:
            yield event.plain_result(warn)
        if event.get_platform_name() == "aiocqhttp":
            await self._send_image_message(event, path, chain)
        else:
            yield event.image_result(str(path))
        event.stop_event()

    # ----- 命令：图生视频 -----

    @filter.command("img2video", alias=set(IMG2VIDEO_ALIASES[1:]))
    async def cmd_img2video(self, event: AstrMessageEvent):
        text = _strip_command_prefix(event.message_str.strip(), IMG2VIDEO_ALIASES)
        positive, negative, _chain, _width, _height, _scale = self._parse_params(text)
        # 从 positive 中再额外提取 fps / length
        fps_value: Optional[float] = None
        length_value: Optional[float] = None
        if positive:
            fps_pattern = r'(?:\s+|^)(?:fps|帧率)\s*[:=]?\s*(\d+(?:\.\d+)?)'
            m = re.search(fps_pattern, positive, re.IGNORECASE)
            if m:
                fps_value = float(m.group(1))
                positive = re.sub(fps_pattern, '', positive, flags=re.IGNORECASE).strip()

            length_pattern = r'(?:\s+|^)(?:length|len|时长|长度|秒)\s*[:=]?\s*(\d+(?:\.\d+)?)'
            m = re.search(length_pattern, positive, re.IGNORECASE)
            if m:
                length_value = float(m.group(1))
                positive = re.sub(length_pattern, '', positive, flags=re.IGNORECASE).strip()

        video_data, error = await self._generate_video(event, positive, negative, fps=fps_value, length=length_value)
        if video_data is None:
            if error:
                yield event.plain_result(error)
            return
        temp_file = self.temp_dir / f"{uuid.uuid4().hex}.mp4"
        with open(temp_file, "wb") as f:
            f.write(video_data)

        if event.get_platform_name() == "aiocqhttp":
            try:
                await self._send_video_message(event, temp_file)
            except Exception as e:
                logger.error(f"[图生视频] 视频发送失败 ({type(e).__name__})")
                yield event.plain_result("⚠️ 视频已生成但发送失败，请检查文件服务或共享路径。")
                return
        else:
            yield event.chain_result([VideoComponent.fromFileSystem(str(temp_file))])

        event.stop_event()

    # ----- LLM 工具：结果发送与结构化参数 -----

    async def _send_tool_image(self, event, data, error):
        result = {"status": "failed", "media_type": "image", "media_sent": False, "file_path": None, "feedback_hint": COMPLETION_FEEDBACK_HINT}
        if data is None:
            result["message"] = error or "请求未执行：当前会话无使用权限"
            return json.dumps(result, ensure_ascii=False)
        try:
            path, warn = self._maybe_compress_for_platform(data, event.get_platform_name())
            result["file_path"] = str(path.resolve())
            if warn:
                result["warning"] = warn
            if event.get_platform_name() == "aiocqhttp":
                await self._send_image_message(event, path, self.default_chain)
            else:
                await event.send(event.image_result(str(path)))
        except Exception as error:
            logger.error(f"[ComfyUI] 工具图片发送失败 ({type(error).__name__})")
            result["status"] = "delivery_failed" if result["file_path"] else "failed"
            result["message"] = "图片已生成，但保存或发送失败。请检查平台日志，不要重复提交生成任务。"
            return json.dumps(result, ensure_ascii=False)
        result.update(status="success", media_sent=True, message="图片已生成并发送到当前会话。")
        return json.dumps(result, ensure_ascii=False)

    async def tool_generate_image(self, event: AstrMessageEvent, prompt: str, negative=None, width=None, height=None, scale=None):
        data, error = await self._generate_image(event, "qwen", prompt, negative, width, height, scale, notify_progress=False)
        return await self._send_tool_image(event, data, error)

    async def tool_edit_image(self, event: AstrMessageEvent, prompt: str, negative=None, image_indices=None, width=None, height=None, scale=None, image_paths=None):
        data, error = await self._generate_image(event, "qwen", prompt, negative, width, height, scale,
                                                  mode="edit", image_indices=image_indices, image_paths=image_paths, notify_progress=False)
        return await self._send_tool_image(event, data, error)

    async def tool_draw_sd(self, event: AstrMessageEvent, prompt: str, negative=None, width=None, height=None, scale=None):
        data, error = await self._generate_image(event, "sd", prompt, negative, width, height, scale, notify_progress=False)
        return await self._send_tool_image(event, data, error)

    async def tool_image_to_video(self, event: AstrMessageEvent, prompt: str = "", negative: str = "", image_index: int = 1, fps=None, length=None, image_path=None):
        data, error = await self._generate_video(event, prompt, negative, image_index, fps, length, image_path=image_path, notify_progress=False)
        result = {"status": "failed", "media_type": "video", "media_sent": False, "file_path": None, "feedback_hint": COMPLETION_FEEDBACK_HINT}
        if data is None:
            result["message"] = error or "请求未执行：当前会话无使用权限"
            return json.dumps(result, ensure_ascii=False)
        path = self.temp_dir / f"{uuid.uuid4().hex}.mp4"
        try:
            path.write_bytes(data)
            result["file_path"] = str(path.resolve())
            if event.get_platform_name() == "aiocqhttp":
                await self._send_video_message(event, path)
            else:
                await event.send(event.chain_result([VideoComponent.fromFileSystem(str(path))]))
        except Exception as error:
            logger.error(f"[ComfyUI] 工具视频发送失败 ({type(error).__name__})")
            result["status"] = "delivery_failed" if result["file_path"] else "failed"
            result["message"] = "视频已生成，但保存或发送失败。请检查平台日志，不要重复提交生成任务。"
            return json.dumps(result, ensure_ascii=False)
        result.update(status="success", media_sent=True, message="视频已生成并发送到当前会话。")
        return json.dumps(result, ensure_ascii=False)

    async def tool_image_tagger(self, event: AstrMessageEvent, image_index: int = 1, image_path=None):
        text, error = await self._get_image_tags(event, image_index, image_path=image_path, notify_progress=False)
        return text if text is not None else error or "请求未执行：当前会话无使用权限"
