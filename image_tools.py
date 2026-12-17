import base64
import io
import json
import math
import time
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageOps

from .api_client import VapeurAsyncClient
from .image_call import clean, current_call, response_id


SUPPORTED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_IMAGE_MODEL = "gpt-image-2"
BANANAPRO_IMAGE_MODEL = "bananapro"
BANANAPRO_API_MODEL = "gemini-3-pro-image"
DEFAULT_IMAGE_PIXEL_BUDGET = 2048 * 2048
NANO_BANANA_ASPECT_RATIOS = {
    "1:1": 1 / 1,
    "1:4": 1 / 4,
    "4:1": 4 / 1,
    "1:8": 1 / 8,
    "8:1": 8 / 1,
    "2:3": 2 / 3,
    "3:2": 3 / 2,
    "3:4": 3 / 4,
    "4:3": 4 / 3,
    "4:5": 4 / 5,
    "5:4": 5 / 4,
    "9:16": 9 / 16,
    "16:9": 16 / 9,
    "21:9": 21 / 9,
}


def image_size_for_pixel_budget(width, height, pixel_budget=DEFAULT_IMAGE_PIXEL_BUDGET):
    """Preserve an image ratio while targeting a total pixel budget."""
    width = int(width)
    height = int(height)
    if width <= 0 or height <= 0:
        raise ValueError("source image dimensions must be positive.")
    ratio = width / height
    # gpt-image-2 accepts aspect ratios up to 3:1.
    ratio = min(3.0, max(1.0 / 3.0, ratio))
    target_width = math.sqrt(int(pixel_budget) * ratio)
    target_height = math.sqrt(int(pixel_budget) / ratio)
    output_width = max(16, int(round(target_width / 16.0)) * 16)
    output_height = max(16, int(round(target_height / 16.0)) * 16)
    return output_width, output_height


def automatic_edit_size(image_path, model=DEFAULT_IMAGE_MODEL):
    with Image.open(image_path) as image:
        width, height = image.size
    output_width, output_height = image_size_for_pixel_budget(width, height)
    return validate_image_size(model, f"{output_width}x{output_height}")


def validate_image_size(model, size):
    normalized = str(size or "").strip().lower()
    if normalized == "auto":
        return normalized
    try:
        width, height = [int(part) for part in normalized.split("x", 1)]
    except (TypeError, ValueError) as exc:
        raise ValueError("size must be 'auto' or WIDTHxHEIGHT.") from exc
    if width <= 0 or height <= 0:
        raise ValueError("size dimensions must be positive.")
    if model == "gpt-image-2":
        long_edge = max(width, height)
        short_edge = min(width, height)
        pixels = width * height
        if (
            long_edge > 3840
            or width % 16
            or height % 16
            or long_edge / short_edge > 3
            or not 655360 <= pixels <= 8294400
        ):
            raise ValueError(
                "gpt-image-2 size requires edges divisible by 16, max edge 3840, "
                "aspect ratio at most 3:1, and 655360-8294400 total pixels."
            )
    return f"{width}x{height}"


def scan_images(path, limit=200):
    path = Path(path)
    candidates = [path] if path.is_file() else sorted(path.rglob("*"))
    result = []
    for candidate in candidates:
        if candidate.is_file() and candidate.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS:
            try:
                with Image.open(candidate) as image:
                    image.verify()
                result.append(candidate.resolve())
            except (OSError, ValueError):
                continue
        if len(result) >= limit:
            break
    return result


def tensor_to_pil_batch(images):
    if images is None:
        return []
    if hasattr(images, "detach"):
        array = images.detach().cpu().numpy()
    else:
        array = np.asarray(images)
    if array.ndim != 4 or array.shape[-1] not in (3, 4):
        raise ValueError("IMAGE input must be a BHWC tensor with RGB or RGBA channels.")
    result = []
    for item in array:
        pixels = np.rint(np.clip(item, 0.0, 1.0) * 255.0).astype(np.uint8)
        result.append(Image.fromarray(pixels, "RGBA" if pixels.shape[-1] == 4 else "RGB"))
    return result


def mask_to_pil(mask, size):
    if mask is None:
        return None
    if hasattr(mask, "detach"):
        array = mask.detach().cpu().numpy()
    else:
        array = np.asarray(mask)
    if array.ndim == 3:
        array = array[0]
    if array.ndim != 2:
        raise ValueError("MASK input must be a BHW or HW tensor.")
    alpha = np.rint((1.0 - np.clip(array, 0.0, 1.0)) * 255.0).astype(np.uint8)
    return Image.fromarray(alpha, "L").resize(size, Image.Resampling.LANCZOS)


def save_input_images(images, target_dir, start_index=1):
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, image in enumerate(tensor_to_pil_batch(images), int(start_index)):
        path = target_dir / f"comfyui_input_{index:03d}.png"
        image.convert("RGB").save(path, format="PNG")
        paths.append(path.resolve())
    return paths


def image_data_url(path, max_edge=1024):
    with Image.open(path) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _decode_image_response(data):
    items = data.get("data")
    if not isinstance(items, list) or not items:
        raise ValueError("Image response did not contain data items.")
    return items


class VapeurImageClient:
    def __init__(self, api_key, timeout=600, max_retries=1, retry_delay=2.0, transport=None):
        self.api_key = api_key
        self.max_retries = max(0, int(max_retries))
        self.retry_delay = max(0.0, float(retry_delay))
        self.client = VapeurAsyncClient(
            base_url="https://api.vapeur.ai",
            timeout=httpx.Timeout(float(timeout)),
            transport=transport,
        )
        self.download_client = httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout)),
            follow_redirects=True,
            transport=transport,
        )

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.api_key}"}

    async def _request(self, method, path, **kwargs):
        call = current_call.get()
        if call:
            call.begin()
        started = time.monotonic()
        try:
            response = await self.client.request(method, path, headers=self.headers, **kwargs)
        except httpx.RequestError as exc:
            if call:
                call.meta['request_ms'] = round((time.monotonic() - started) * 1000)
                # Read/write timeouts remain unresolved even if a backup endpoint is available.
                if not call.completed_requests and isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                    call.release()
            raise
        duration = round((time.monotonic() - started) * 1000)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        fields = payload if isinstance(payload, dict) else {}
        error = fields.get('error')
        message = error.get('message') if isinstance(error, dict) else error
        message = message or fields.get('message')
        if not message and not response.is_success and response.headers.get('content-type', '').startswith('text/plain'):
            message = response.text[:1000]
        message = message or response.reason_phrase
        if call:
            request_id = response_id(response.headers, fields, message)
            call.response(response.status_code, clean(request_id, self.api_key, limit=96), duration)
        if not response.is_success or error:
            prompt = (kwargs.get('data') or kwargs.get('json') or {}).get('prompt')
            detail = clean(message, self.api_key, prompt)
            raise ValueError(f'Vapeur image API error {response.status_code}: {detail}')
        if call:
            call.stage = 'decode'
        if payload is None:
            raise ValueError('Image API returned invalid JSON.')
        return payload

    async def _materialize(self, payload):
        images = []
        call = current_call.get()
        for item in _decode_image_response(payload):
            if call:
                call.stage = 'decode'
            encoded = item.get("b64_json")
            if encoded:
                raw = base64.b64decode(encoded, validate=True)
            elif item.get("url"):
                if call:
                    call.stage = 'download'
                response = await self.download_client.get(item["url"])
                if call:
                    call.event('image_download', f'图片下载 HTTP {response.status_code}', download_status=response.status_code)
                response.raise_for_status()
                if call:
                    call.stage = 'decode'
                content_type = response.headers.get("content-type", "")
                if content_type and not content_type.startswith("image/"):
                    raise ValueError(f"Image URL returned unexpected content type: {content_type}")
                raw = response.content
            else:
                raise ValueError("Image result contained neither b64_json nor url.")
            if len(raw) > 25 * 1024 * 1024:
                raise ValueError("Downloaded image exceeded the 25 MB safety limit.")
            try:
                with Image.open(io.BytesIO(raw)) as image:
                    images.append(image.convert("RGB").copy())
            except OSError as exc:
                raise ValueError("Image API returned invalid image bytes.") from exc
        return images

    async def generate(self, prompt, model=DEFAULT_IMAGE_MODEL, n=1, size="1024x1024"):
        size = validate_image_size(model, size)
        payload = {
            "model": model,
            "prompt": prompt,
            "n": max(1, min(int(n), 10)),
            "size": size,
            "quality": "high",
            "output_format": "png",
        }
        result = await self._request("POST", "/v1/images/generations", json=payload)
        return await self._materialize(result)

    async def edit(
        self,
        prompt,
        image_paths,
        model=DEFAULT_IMAGE_MODEL,
        n=1,
        size="auto",
        mask=None,
        size_reference=None,
    ):
        paths = [Path(path).resolve() for path in image_paths]
        if not paths:
            raise ValueError("Image editing requires at least one input image.")
        if len(paths) > 16:
            raise ValueError("Image editing supports at most 16 input images per request.")
        if sum(path.stat().st_size for path in paths) > 25 * 1024 * 1024:
            raise ValueError("Image editing input files must total no more than 25 MB.")
        size = (
            automatic_edit_size(size_reference or paths[0], model=model)
            if str(size or "").strip().lower() == "auto"
            else validate_image_size(model, size)
        )
        files = []
        handles = []
        try:
            for path in paths:
                handle = path.open("rb")
                handles.append(handle)
                files.append(("image", (path.name, handle, _content_type(path))))
            if mask:
                mask_path = Path(mask).resolve()
                handle = mask_path.open("rb")
                handles.append(handle)
                files.append(("mask", (mask_path.name, handle, "image/png")))
            data = {
                "model": model,
                "prompt": prompt,
                "n": str(max(1, min(int(n), 10))),
                "size": size,
                "quality": "high",
                "output_format": "png",
            }
            response = await self._request("POST", "/v1/images/edits", data=data, files=files)
        finally:
            for handle in handles:
                handle.close()
        return await self._materialize(response)

    async def close(self):
        await self.client.aclose()
        await self.download_client.aclose()


def _nearest_nano_banana_aspect_ratio(width, height):
    ratio = width / height
    return min(
        NANO_BANANA_ASPECT_RATIOS,
        key=lambda name: abs(math.log(ratio / NANO_BANANA_ASPECT_RATIOS[name])),
    )


def nano_banana_image_config(size, reference_path=None):
    normalized = str(size or "auto").strip().lower()
    if normalized == "auto":
        if reference_path:
            with Image.open(reference_path) as image:
                aspect_ratio = _nearest_nano_banana_aspect_ratio(*image.size)
        else:
            aspect_ratio = "1:1"
        return {"aspectRatio": aspect_ratio, "imageSize": "1K"}
    width, height = [int(part) for part in validate_image_size("bananapro", normalized).split("x")]
    aspect_ratio = _nearest_nano_banana_aspect_ratio(width, height)
    long_edge = max(width, height)
    if long_edge <= 512:
        image_size = "512"
    elif long_edge <= 1536:
        image_size = "1K"
    elif long_edge <= 3072:
        image_size = "2K"
    else:
        image_size = "4K"
    return {"aspectRatio": aspect_ratio, "imageSize": image_size}


class VapeurNanoBananaClient(VapeurImageClient):
    @property
    def headers(self):
        return {"x-goog-api-key": self.api_key}

    @staticmethod
    def _payload(prompt, size, image_paths=(), size_reference=None):
        parts = [{"text": prompt}]
        for path in image_paths:
            parts.append(
                {
                    "inlineData": {
                        "mimeType": _content_type(path),
                        "data": base64.b64encode(Path(path).read_bytes()).decode("ascii"),
                    }
                }
            )
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseModalities": ["IMAGE", "TEXT"],
                "imageConfig": nano_banana_image_config(
                    size,
                    reference_path=size_reference or (image_paths[0] if image_paths else None),
                ),
            },
        }

    @staticmethod
    def _materialize_nano_banana(payload):
        images = []
        for candidate in payload.get("candidates") or []:
            content = candidate.get("content") or {}
            for part in content.get("parts") or []:
                inline_data = part.get("inlineData") or {}
                encoded = inline_data.get("data")
                if not encoded:
                    continue
                try:
                    raw = base64.b64decode(encoded, validate=True)
                    if len(raw) > 25 * 1024 * 1024:
                        raise ValueError("Vapeur Nano Banana image exceeded 25 MB.")
                    with Image.open(io.BytesIO(raw)) as image:
                        images.append(image.convert("RGB").copy())
                except (ValueError, OSError) as exc:
                    raise ValueError("Vapeur Nano Banana returned invalid image data.") from exc
        if not images:
            raise ValueError("Vapeur Nano Banana response did not contain an image.")
        return images

    async def _generate(self, prompt, size, image_paths=(), n=1, size_reference=None):
        images = []
        path = f"/gemini/v1beta/models/{BANANAPRO_API_MODEL}:generateContent"
        payload = self._payload(prompt, size, image_paths, size_reference=size_reference)
        for _ in range(max(1, min(int(n), 10))):
            response = await self._request("POST", path, json=payload)
            images.extend(self._materialize_nano_banana(response))
        return images

    async def generate(self, prompt, model=BANANAPRO_IMAGE_MODEL, n=1, size="1024x1024"):
        if model != BANANAPRO_IMAGE_MODEL:
            raise ValueError(f"Unsupported Nano Banana image model: {model}")
        return await self._generate(prompt, size, n=n)

    async def edit(
        self,
        prompt,
        image_paths,
        model=BANANAPRO_IMAGE_MODEL,
        n=1,
        size="auto",
        mask=None,
        size_reference=None,
    ):
        paths = [Path(path).resolve() for path in image_paths]
        if not paths:
            raise ValueError("Nano Banana image editing requires at least one input image.")
        if len(paths) > 16:
            raise ValueError("Nano Banana image editing supports at most 16 input images.")
        if sum(path.stat().st_size for path in paths) > 25 * 1024 * 1024:
            raise ValueError("Nano Banana input images must total no more than 25 MB.")
        if mask:
            raise ValueError("Nano Banana does not support mask input.")
        output_size = (
            "auto"
            if str(size or "").strip().lower() == "auto"
            else validate_image_size(model, size)
        )
        return await self._generate(
            prompt,
            output_size,
            image_paths=paths,
            n=n,
            size_reference=size_reference,
        )


def create_image_client(image_model, runtime_config, transport=None):
    client_type = VapeurNanoBananaClient if image_model == BANANAPRO_IMAGE_MODEL else VapeurImageClient
    return client_type(
        api_key=runtime_config["api_key"],
        timeout=runtime_config["timeout"],
        max_retries=runtime_config["max_retries"],
        retry_delay=runtime_config["retry_delay"],
        transport=transport,
    )


def _content_type(path):
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(Path(path).suffix.lower(), "application/octet-stream")


def save_generated_images(images, artifact_store, output_name):
    records = []
    base = Path(output_name).stem or "generated"
    for index, image in enumerate(images, 1):
        suffix = f"_{index:02d}" if len(images) > 1 else ""
        path = artifact_store.output_path(f"{base}{suffix}.png")
        image.convert("RGB").save(path, format="PNG")
        records.append(artifact_store.add(path, width=image.width, height=image.height))
    return records


def compose_contact_sheet(image_paths, artifact_store, output_name="contact_sheet.png", columns=3):
    images = []
    for path in image_paths:
        with Image.open(path) as image:
            images.append(image.convert("RGB").copy())
    if not images:
        raise ValueError("Contact sheet requires at least one image.")
    thumb = 512
    rows = (len(images) + columns - 1) // columns
    canvas = Image.new("RGB", (columns * thumb, rows * thumb), "white")
    for index, image in enumerate(images):
        fitted = ImageOps.contain(image, (thumb - 24, thumb - 24), Image.Resampling.LANCZOS)
        x = (index % columns) * thumb + (thumb - fitted.width) // 2
        y = (index // columns) * thumb + (thumb - fitted.height) // 2
        canvas.paste(fitted, (x, y))
    return save_generated_images([canvas], artifact_store, output_name)[0]


def records_to_preview(records, max_edge=2048):
    images = []
    for record in records:
        if record.status != "success" or not record.content_type.startswith("image/"):
            continue
        with Image.open(record.path) as image:
            image = image.convert("RGB")
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            images.append(image.copy())
    if not images:
        array = np.zeros((1, 64, 64, 3), dtype=np.float32)
    else:
        width = max(image.width for image in images)
        height = max(image.height for image in images)
        batch = []
        for image in images:
            canvas = Image.new("RGB", (width, height), "white")
            canvas.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
            batch.append(np.asarray(canvas, dtype=np.float32) / 255.0)
        array = np.stack(batch, axis=0)
    try:
        import torch

        return torch.from_numpy(array)
    except ImportError:
        return array


def artifact_json(records):
    return json.dumps([record.__dict__ for record in records], ensure_ascii=False, indent=2)
