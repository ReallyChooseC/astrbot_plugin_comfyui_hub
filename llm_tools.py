from astrbot.core.agent.tool import FunctionTool

try:
    from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
except ModuleNotFoundError as exc:
    if exc.name != "astrbot.core.astr_agent_runtime":
        raise
    # AstrBot before 4.30
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor


class ComfyUITool(FunctionTool):
    """通过 call 接口执行，避免插件加载器再次绑定已绑定的实例方法。"""

    def __init__(self, callback, background, **kwargs):
        super().__init__(**kwargs)
        self._callback = callback
        self._background = background

    async def call(self, context, **kwargs):
        if not self._background:
            return await self._callback(context.context.event, **kwargs)
        # 权限包装器可能丢失后台标记，在权限检查后的 call 内交给原生执行器。
        task = FunctionTool(
            name=self.name, description=self.description, parameters=self.parameters,
            handler=self._callback, is_background_task=True,
        )
        async for result in FunctionToolExecutor.execute(task, context, **kwargs):
            if result is not None:
                return result

COMPLETION_FEEDBACK_HINT = (
    "文字反馈可选：按用户需求和会话语境决定是否补充一句；无需反馈时可不发消息。"
    "media_sent=true 仅表示媒体已发送，不代表禁止文字反馈；不要重复发送同一媒体。"
    "若选择让用户收到文字反馈，使用 send_message_to_user；仅输出内部总结不会发送到聊天。"
    "依据 status 和 message 说明实际结果，不把已提交当作成功，不在未查看媒体时评价画面或视频内容。"
    "不要自动再次生成；delivery_failed 表示已有产物但发送失败，可处理现有文件。"
    "file_path 是内部产物路径，除非用户索要或后续操作需要，不主动展示路径、任务 ID 或实现细节。"
)


def create_tools(plugin):
    prompt = {
        "type": "string", "minLength": 1,
        "description": "使用中文或英文自然语言，保留用户指定的主体种类、数量、动作、相对位置和文字原文。补足必要表达即可，不擅自增加主体、情节或限制；不堆砌通用画质词。",
    }
    edit_prompt = {
        "type": "string", "minLength": 1,
        "description": "使用中文或英文自然语言，说明要改什么、哪些内容保持不变；多图时用 <image1>、<image2> 等指明各图用途，编号按最终输入顺序。只修改用户要求的范围。",
    }
    anime_prompt = {
        "type": "string", "minLength": 1,
        "description": "将简单动漫需求整理成英文逗号分隔的标签或短语，不直接传中文句子。保留主体种类和数量，不默认添加人物或把动物改成人。复杂动作、接触关系和多条件要求应改用精细生成，不能靠翻译成英文继续使用轻量工具。",
    }
    anime_negative = {"type": "string", "description": "可选英文负面标签。未明确需要时省略，沿用已有配置；不要机械添加与用户要求的夸张风格或动作相冲突的词。"}
    negative = {"type": "string", "description": "可选的不希望出现的内容。未明确需要时省略，不机械套用通用负面词，也不要否定用户要求的主体或效果。"}
    size = {
        "width": {"type": "integer", "description": "可选输出宽度（像素）。仅在用户指定尺寸或需要特定画幅时填写；否则省略，不随意设置为 512。"},
        "height": {"type": "integer", "description": "可选输出高度（像素）。仅在用户指定尺寸或需要特定画幅时填写；否则省略，沿用工作流。"},
        "scale": {"type": "number", "description": "仅当用户要求放大时填写，例如 2。否则省略，不默认追加放大操作。"},
    }
    image_index = {"type": "integer", "minimum": 1, "default": 1, "description": "当前消息及引用消息中的图片序号，从 1 开始；未指定时使用第一张。"}
    image_path = {
        "type": "string",
        "description": "已知存在的代码执行器图片路径，本地或当前会话沙箱均可。使用工具实际返回的路径，不猜测、不传 URL；相对路径按执行器工作区解析。指定后不使用消息图片序号。",
    }

    def tool(name, description, handler, properties, required, active, background=True):
        if background:
            description += (
                " 后台提交返回任务 ID，不代表已完成，不要重复提交。"
                "完成结果回传 status、file_path、media_sent、message 和 feedback_hint；"
                "媒体会发送到当前会话，额外文字反馈可选，按实际结果和反馈建议处理。"
            )
        return ComfyUITool(
            name=name, description=description, callback=handler, active=active,
            background=background,
            parameters={"type": "object", "properties": properties, "required": required, "additionalProperties": False},
        )

    return [
        tool("comfyui_generate_image",
             "精细文生图，支持中文/英文。优先用于非典型动作、明确肢体姿势、物体接触、空间关系、多主体互动、复杂构图或指定文字，也用于一般非动漫生成。先判断用户原始要求的动作和关系复杂度，再判断画风；漫画风格或短请求不等于简单。仅简单动漫头像、常规姿势且无严格关系要求时用 comfyui_generate_anime。需要依据现有图片时用 comfyui_edit_image；本工具不使用输入图片。",
             plugin.tool_generate_image, {"prompt": prompt, "negative": negative, **size}, ["prompt"], plugin._qwen_engine is not None),
        tool("comfyui_edit_image",
             "参考图编辑、合成及参考图驱动的生成。需要修改已有图、保留主体或参考多图时使用，动漫图片也适用。输入只能来自当前/引用消息或已知的执行器图片路径；缺图时请用户提供图片，不编造输入，也不改成纯文生图。",
             plugin.tool_edit_image, {"prompt": edit_prompt, "negative": negative, "image_indices": {
                 "type": "array", "items": {"type": "integer", "minimum": 1},
                 "description": "可选消息图片序号列表，按给定顺序选择。没有文件路径且省略或留空时使用全部消息图片。最终最多 16 张参考图。",
             }, "image_paths": {
                 "type": "array", "items": {"type": "string"}, "maxItems": 16,
                 "description": "已知存在的执行器图片路径列表，不猜测路径。单独提供时只用文件图；与 image_indices 同时提供时，选中的消息图在前，文件图在后；最终顺序依次对应 <image1> 等。",
             }, **size}, ["prompt"], plugin._qwen_engine is not None),
        tool("comfyui_generate_anime",
             "轻量动漫文生图，适合简单头像、单一角色、站立/坐姿等常规姿势和简单氛围；使用英文标签或短语。没有严格细节或关系要求的动漫优先选本工具。动物攀爬、四肢分别接触物体、多主体互动、精确空间关系或文字要求应选 comfyui_generate_image，即使画风是漫画。按用户原始需求选择，不以自行扩写的光照/画质标签提高复杂度，也不靠翻译复杂要求来强行使用本工具。",
             plugin.tool_draw_sd, {"prompt": anime_prompt, "negative": anime_negative, **size}, ["prompt"], plugin.txt2img is not None),
        tool("comfyui_image_to_video",
             "将一张已有图片生成为视频。需要当前/引用消息图片或已知的执行器图片路径；缺图时请用户提供，不调用文生图来擅自补图。主要描述期望的运动与镜头变化，保持用户要求的主体。",
             plugin.tool_image_to_video, {"prompt": {"type": "string", "description": "运动或镜头指令，可为空；不擅自增加角色、剧情或转场。"}, "negative": negative, "image_index": image_index, "image_path": image_path,
                 "fps": {"type": "number", "description": "仅在用户要求帧率时填写；否则省略，沿用工作流。"},
                 "length": {"type": "number", "description": "用户要求的视频秒数；未指定时省略。总帧数受配置限制。"}}, [], plugin._img2video_engine is not None),
        tool("comfyui_image_tagger",
             "提取一张已有图片的 Danbooru 风格标签，直接返回给 LLM，可用于组织绘图提示词。仅在用户要求识别标签、提取提示词或确实需要这些标签时调用，不作为每次绘图的固定前置步骤。标签是识别结果，不等于可靠的文字识别、精确空间关系或完整图像描述；缺图时请用户提供图片。",
             plugin.tool_image_tagger, {"image_index": image_index, "image_path": image_path}, [], plugin.img2txt is not None, background=False),
    ]
