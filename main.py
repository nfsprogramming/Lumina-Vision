# pyre-strict
from collections import defaultdict, deque
import base64
from io import BytesIO
import logging
import os
import random
import threading
import time
from typing import Literal
from urllib.parse import quote

import cv2
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import nltk
from nltk.corpus import stopwords
from nltk.tokenize import word_tokenize
import numpy as np
from PIL import Image
from pydantic import BaseModel, Field, field_validator
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("lumina")

# Prevent decompression bomb attacks
Image.MAX_IMAGE_PIXELS = 4096 * 4096
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB cap on upstream image responses

# --- Optional Imports (Heavy NLP) ---
TRANSFORMERS_AVAILABLE = False
try:
    import torch
    from transformers import pipeline
    TRANSFORMERS_AVAILABLE = True
except ImportError:
    pass

# --- Setup NLTK ---
try:
    nltk.data.find('tokenizers/punkt')
    nltk.data.find('corpora/stopwords')
except LookupError:
    try:
        nltk.download('punkt', quiet=True)
        nltk.download('stopwords', quiet=True)
    except Exception as exc:
        logger.warning("Failed to download NLTK data: %s", exc)

app = FastAPI(
    title="Lumina Vision API",
    docs_url=None if os.getenv("DISABLE_DOCS", "false").lower() == "true" else "/docs",
    redoc_url=None,
)

# Restrict CORS origins via environment variable instead of wildcard + credentials
_raw_origins = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://localhost:8080",
)
ALLOWED_ORIGINS = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

# --- Rate Limiting & Security Headers ---
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "20"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
TRUST_PROXY = os.getenv("TRUST_PROXY", "false").lower() == "true"
_rate_lock = threading.Lock()
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def _get_client_ip(request: Request) -> str:
    if TRUST_PROXY:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    if request.method == "POST" and request.url.path in ("/generate", "/enhance"):
        client_ip = _get_client_ip(request)
        now = time.monotonic()
        with _rate_lock:
            bucket = _rate_buckets[client_ip]
            while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SECONDS:
                bucket.popleft()
            if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
                retry_after = max(1, int(RATE_LIMIT_WINDOW_SECONDS - (now - bucket[0])))
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please wait before retrying."},
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cache-Control"] = "no-store"
    return response

# --- NLP Section: Prompt Generation ---
# --- NLP Section: Prompt Generation ---
prompt_generator = None
model_loaded = False
model_load_error = None

def get_prompt_generator():
    global prompt_generator, model_loaded, model_load_error
    if model_loaded:
        return prompt_generator
    
    if not TRANSFORMERS_AVAILABLE:
        return None

    try:
        print("Loading NLP Model (Lazy Load)...")
        # Full Power: Use GPU if available
        device = 0 if torch.cuda.is_available() else -1
        prompt_generator = pipeline("text-generation", model="distilgpt2", device=device)
        model_loaded = True
        return prompt_generator
    except Exception as e:
        print(f"Warning: NLP model failed to load: {e}")
        model_load_error = str(e)
        model_loaded = True # Stop trying
        return None

def nlp_enhance_prompt(user_prompt):
    generator = get_prompt_generator()
    if not generator:
        return user_prompt + ", highly detailed, 8k, cinematic lighting"
    
    input_text = f"A beautiful, detailed image of {user_prompt}, featuring"
    try:
        responses = generator(
            input_text, 
            max_length=len(input_text)+150, 
            num_return_sequences=1, 
            truncation=True,
            repetition_penalty=1.2,
            no_repeat_ngram_size=3,
            temperature=0.9,
            do_sample=True
        )
        generated_text = responses[0]['generated_text']
        clean_text = generated_text.replace(input_text, "").strip()
        if "." in clean_text:
            clean_text = clean_text.split(".")[0]
        return f"{user_prompt}, {clean_text}"
    except Exception as e:
        print(f"Generation Error: {e}")
        return user_prompt

def nltk_process_prompt(prompt):
    try:
        stop_words = set(stopwords.words('english'))
        word_tokens = word_tokenize(prompt)
        filtered_sentence = [w for w in word_tokens if not w.lower() in stop_words and len(w) > 2]
        return ", ".join(filtered_sentence) + ", vivid, masterpiece, 8k resolution"
    except Exception:
        return prompt + ", 8k"

def apply_opencv_filter(pil_image: Image.Image, filter_type: str) -> Image.Image:
    rgb_image = pil_image.convert("RGB")
    open_cv_image = np.array(rgb_image)[:, :, ::-1].copy()

    if filter_type == "Grayscale":
        processed_image = cv2.cvtColor(open_cv_image, cv2.COLOR_BGR2GRAY)
        processed_image = cv2.cvtColor(processed_image, cv2.COLOR_GRAY2RGB)
    elif filter_type == "Canny Edge":
        gray = cv2.cvtColor(open_cv_image, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 100, 200)
        processed_image = cv2.cvtColor(edges, cv2.COLOR_GRAY2RGB)
    elif filter_type == "Blur":
        processed_image = cv2.GaussianBlur(open_cv_image, (15, 15), 0)
        processed_image = cv2.cvtColor(processed_image, cv2.COLOR_BGR2RGB)
    else:
        return rgb_image

    return Image.fromarray(processed_image)


def _read_bounded_image(response: requests.Response) -> Image.Image:
    content_type = response.headers.get("content-type", "")
    if content_type and not content_type.lower().startswith("image/"):
        raise HTTPException(status_code=502, detail="Upstream service returned a non-image response.")

    chunks = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        if not chunk:
            continue
        chunks.extend(chunk)
        if len(chunks) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=502, detail="Upstream image exceeded maximum allowed size.")

    image = Image.open(BytesIO(bytes(chunks)))
    return image.convert("RGB")


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)
    nlp_mode: Literal["None", "Transformer (Creative)", "NLTK (Keywords)"] = "None"
    filter: Literal["None", "Grayscale", "Canny Edge", "Blur"] = "None"
    width: int = Field(1024, ge=256, le=1536)
    height: int = Field(1024, ge=256, le=1536)
    seed: int = Field(-1, ge=-1, le=2147483647)

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Prompt cannot be empty or whitespace.")
        return cleaned


class EnhanceRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Prompt cannot be empty or whitespace.")
        return cleaned


@app.get("/health")
def health_check():
    return {"status": "online"}


@app.post("/enhance")
def enhance(req: EnhanceRequest):
    try:
        enhanced = nlp_enhance_prompt(req.prompt)
        return {"enhanced": enhanced}
    except Exception:
        logger.exception("Prompt enhancement failed")
        raise HTTPException(status_code=500, detail="Prompt enhancement failed. Please try again.")


@app.post("/generate")
def generate(req: GenerateRequest):
    status = []
    final_prompt = req.prompt

    if req.nlp_mode == "Transformer (Creative)":
        final_prompt = nlp_enhance_prompt(req.prompt)
        status.append(f"Enhanced prompt: {final_prompt}")
    elif req.nlp_mode == "NLTK (Keywords)":
        final_prompt = nltk_process_prompt(req.prompt)
        status.append(f"NLTK optimized: {final_prompt}")

    seed = req.seed if req.seed != -1 else random.randint(0, 1000000)
    encoded_prompt = quote(final_prompt, safe="")
    url = (
        f"https://image.pollinations.ai/prompt/{encoded_prompt}"
        f"?width={req.width}&height={req.height}&seed={seed}&nologo=true"
    )

    for attempt in range(3):
        try:
            headers = {"User-Agent": "LuminaVision/1.0"}
            api_key = os.getenv("POLLINATIONS_API_KEY")
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            with requests.get(
                url,
                headers=headers,
                timeout=(10, 60),
                stream=True,
                allow_redirects=False,
            ) as response:
                if response.status_code == 200:
                    image = _read_bounded_image(response)
                    if req.filter != "None":
                        image = apply_opencv_filter(image, req.filter)

                    buffered = BytesIO()
                    image.save(buffered, format="JPEG")
                    img_str = base64.b64encode(buffered.getvalue()).decode()
                    return {
                        "image": f"data:image/jpeg;base64,{img_str}",
                        "final_prompt": final_prompt,
                        "logs": "\n".join(status),
                    }
                if response.status_code == 429:
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                        continue
                    raise HTTPException(
                        status_code=429,
                        detail="Pollinations AI is currently under high load. Please wait a moment and try again.",
                    )
                raise HTTPException(
                    status_code=502,
                    detail=f"Upstream synthesis failed with status {response.status_code}.",
                )
        except HTTPException:
            raise
        except Exception:
            logger.exception("Image generation attempt %d failed", attempt + 1)
            if attempt < 2:
                time.sleep(1)
                continue
            raise HTTPException(
                status_code=502,
                detail="Image synthesis service is temporarily unavailable.",
            )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 8001))
    uvicorn.run(app, host="127.0.0.1", port=port)
