import uuid
from io import BytesIO
from typing import Optional

from PIL import Image as PILImage
from astrbot.api import logger

from .comfyui_api import ComfyUIAPI
from .workflow import WorkflowTemplate, randomize_seeds


class QwenImage:
    # ComfyUI 0.37 的 TextEncodeQwenImage21 提供 16 个 Autogrow 输入；官方公开支持 10 张。
    MAX_REFERENCE_IMAGES = 16

    def __init__(self, api: ComfyUIAPI, workflow_path: str):
        self.api = api
        self.template = WorkflowTemplate(workflow_path, ("positive", "negative", "width", "height", "latent", "output_image"))
        self.encode_node = self.template.node_id("positive")
        if self.template.workflow[self.encode_node]["class_type"] != "TextEncodeQwenImage21":
            raise ValueError("Qwen 工作流需要 TextEncodeQwenImage21 节点")
        if self.template.node_id("negative") != self.encode_node:
            raise ValueError("Qwen 的正负提示词必须绑定同一个 TextEncodeQwenImage21 节点")

    @staticmethod
    def _prepare_image(data: bytes) -> bytes:
        with PILImage.open(BytesIO(data)) as image:
            if not getattr(image, "is_animated", False):
                return data
            image.seek(0)
            image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()

    def build_workflow(self, filenames, prompt, negative="", width=None, height=None, scale=None):
        if len(filenames) > self.MAX_REFERENCE_IMAGES:
            raise ValueError(f"当前 ComfyUI 节点最多接收 {self.MAX_REFERENCE_IMAGES} 张参考图")
        workflow = self.template.copy()
        self.template.set(workflow, "positive", prompt)
        self.template.set(workflow, "negative", negative)
        inputs = workflow[self.encode_node]["inputs"]
        for key in list(inputs):
            if key.startswith("images.image_"):
                del inputs[key]
        for index, filename in enumerate(filenames, 1):
            node_id = f"hub_image_{index}"
            while node_id in workflow:
                node_id += "_"
            workflow[node_id] = {"class_type": "LoadImage", "inputs": {"image": filename}}
            inputs[f"images.image_{index}"] = [node_id, 0]

        if filenames and width is None and height is None:
            empty_node = self.template.get(workflow, "latent")[0]
            self.template.set(workflow, "latent", [self.encode_node, 2])
            if workflow[empty_node]["class_type"] == "EmptyLatentImage" and not any(
                isinstance(value, list) and len(value) == 2 and value[0] == empty_node
                for node in workflow.values() for value in node["inputs"].values()
            ):
                del workflow[empty_node]
        else:
            for role, value in (("width", width), ("height", height)):
                if value is not None:
                    self.template.set(workflow, role, max(32, (int(value) + 31) // 32 * 32))

        if scale is not None:
            node_id = "hub_upscale"
            while node_id in workflow:
                node_id += "_"
            workflow[node_id] = {"class_type": "ImageScaleBy", "inputs": {
                "image": self.template.get(workflow, "output_image"),
                "upscale_method": "lanczos", "scale_by": scale,
            }}
            self.template.set(workflow, "output_image", [node_id, 0])
        randomize_seeds(workflow)
        return workflow

    async def generate(self, prompt: str, negative: str = "", image_data_list=None,
                       width=None, height=None, scale=None, max_wait: float = 300.0,
                       on_wait_callback=None, on_submitted_callback=None) -> Optional[bytes]:
        images = image_data_list or []
        if len(images) > self.MAX_REFERENCE_IMAGES:
            raise ValueError(f"当前 ComfyUI 节点最多接收 {self.MAX_REFERENCE_IMAGES} 张参考图")
        filenames = []
        for index, data in enumerate(images, 1):
            try:
                processed = self._prepare_image(data)
            except (OSError, ValueError) as error:
                raise ValueError(f"第 {index} 张图片无法读取") from error
            filename = f"qwen21_{uuid.uuid4().hex}_{index}.png"
            if not await self.api.upload_image(filename, processed):
                raise ValueError(f"第 {index} 张图片上传失败，请重试")
            filenames.append(filename)
        workflow = self.build_workflow(filenames, prompt, negative, width, height, scale)
        result = await self.api.queue_and_wait_image(
            workflow, max_wait=max_wait, on_wait_callback=on_wait_callback,
            on_submitted_callback=on_submitted_callback,
        )
        if not result:
            logger.error("[ComfyUI] Qwen 图片生成失败或等待结果超时")
        return result
