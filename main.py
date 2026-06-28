import os
import sys
import asyncio
import tempfile
import logging
import httpx
from fastapi import FastAPI, File, UploadFile, HTTPException
from fastapi.responses import JSONResponse
from pydub import AudioSegment

# Configure logging to stdout so Docker logs capture everything
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

app = FastAPI(title="Unified Transcription API")

API_ENDPOINTS = [
    "https://transcribe2api-gbnm.onrender.com/transcribe",
    "https://transcribe2api-3352.onrender.com/transcribe",
    "https://transcribe2api-6jv9.onrender.com/transcribe",
    "https://transcribe2api.onrender.com/transcribe",
    "https://transcribe2api-7vu1.onrender.com/transcribe",
    "https://transcribe2api-clg9.onrender.com/transcribe",
]

# Per-chunk timeout: 5 minutes for the request (connect + upload + transcription)
CHUNK_TIMEOUT = httpx.Timeout(300.0, connect=30.0)
# Maximum retries per chunk across different endpoints
MAX_RETRIES = 3


async def transcribe_chunk_with_retry(
    chunk_path: str,
    chunk_index: int,
    filename: str,
    api_queue: asyncio.Queue,
) -> dict:
    """Send a chunk to an API, retrying on different endpoints if one fails."""
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        # Get next available endpoint (with a timeout so we don't wait forever
        # if all endpoints are busy)
        try:
            url = await asyncio.wait_for(api_queue.get(), timeout=60.0)
        except asyncio.TimeoutError:
            logger.warning("Chunk %d attempt %d: no API endpoint available after 60s", chunk_index, attempt)
            last_error = "No API endpoint available (all busy)"
            continue

        logger.info("Chunk %d attempt %d → %s", chunk_index, attempt, url)
        try:
            async with httpx.AsyncClient(timeout=CHUNK_TIMEOUT) as client:
                with open(chunk_path, "rb") as f:
                    files = {"file": (f"{chunk_index}_{filename}", f, "audio/mpeg")}
                    response = await client.post(url, files=files)
                    response.raise_for_status()
                    result = response.json()
                    if isinstance(result, dict) and result.get("success") is False:
                        raise ValueError(f"Backend API error: {result.get('error')}")
                    logger.info(
                        "Chunk %d done (%s) – %d bytes response",
                        chunk_index,
                        url.split("//")[1].split("/")[0],
                        len(response.content),
                    )
                    # Put endpoint back as available
                    await api_queue.put(url)
                    return result
        except (httpx.TimeoutException, httpx.ReadError) as e:
            logger.warning(
                "Chunk %d attempt %d TIMEOUT/READ_ERROR on %s: %s — will retry on another endpoint",
                chunk_index, attempt, url, e,
            )
            last_error = str(e)
            # Put the (possibly slow) endpoint back but at the end of the queue
            await api_queue.put(url)
            continue
        except httpx.HTTPStatusError as e:
            logger.warning(
                "Chunk %d attempt %d HTTP %d on %s: %s — will retry",
                chunk_index, attempt, e.response.status_code, url, e,
            )
            last_error = str(e)
            await api_queue.put(url)
            continue
        except Exception as e:
            logger.error(
                "Chunk %d attempt %d FAILED on %s: %s — will retry",
                chunk_index, attempt, url, e,
            )
            last_error = str(e)
            await api_queue.put(url)
            continue

    # All retries exhausted
    error_msg = f"Chunk {chunk_index} failed after {MAX_RETRIES} attempts. Last error: {last_error}"
    logger.error(error_msg)
    return {"success": False, "error": error_msg}


def merge_responses(responses: list, total_duration_seconds: float) -> dict:
    """Merge transcription responses, offsetting timestamps."""
    if not responses:
        return {}

    base_resp = None
    for resp in responses:
        if resp and "full_response" in resp:
            base_resp = resp
            break
            
    if not base_resp:
        return {"success": False, "error": "All chunks failed to return valid transcription data."}

    merged_text = []
    merged_words = []
    merged_segments = []

    for i, resp in enumerate(responses):
        if not resp or "full_response" not in resp:
            continue

        data = resp.get("full_response", {}).get("data", {})
        transcription = data.get("transcription", {})

        # Each chunk is up to 9 minutes
        offset = i * 540.0

        # Merge text
        text = transcription.get("text", "")
        if text:
            merged_text.append(text)

        # Merge words
        words = transcription.get("words") or []
        for w in words:
            if "start" in w and w["start"] is not None:
                w["start"] += offset
            if "end" in w and w["end"] is not None:
                w["end"] += offset
            merged_words.append(w)

        # Merge segments
        segments = transcription.get("segments") or []
        for s in segments:
            if "start" in s and s["start"] is not None:
                s["start"] += offset
            if "end" in s and s["end"] is not None:
                s["end"] += offset
            seg_words = s.get("words") or []
            for w in seg_words:
                if "start" in w and w["start"] is not None:
                    w["start"] += offset
                if "end" in w and w["end"] is not None:
                    w["end"] += offset
            merged_segments.append(s)

    if "full_response" in base_resp and "data" in base_resp["full_response"]:
        data = base_resp["full_response"]["data"]
        data["file_duration"] = total_duration_seconds

        if "transcription" in data:
            data["transcription"]["text"] = " ".join(merged_text)
            data["transcription"]["words"] = merged_words
            data["transcription"]["segments"] = merged_segments

    return base_resp


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "ok", "endpoints": len(API_ENDPOINTS)}


@app.post("/transcribe")
async def transcribe(file: UploadFile = File(...)):
    """Unified transcription endpoint."""
    logger.info("Received file: %s (content_type=%s)", file.filename, file.content_type)

    with tempfile.TemporaryDirectory() as temp_dir:
        # Stream the upload to disk instead of loading entirely into memory
        input_path = os.path.join(temp_dir, file.filename or "audio_file")
        total_bytes = 0
        with open(input_path, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)  # 1 MB at a time
                if not chunk:
                    break
                f.write(chunk)
                total_bytes += len(chunk)

        logger.info("Saved upload to disk: %s (%.2f MB)", input_path, total_bytes / 1024 / 1024)

        # Load audio using pydub (run in a separate thread to prevent blocking the event loop)
        try:
            audio = await asyncio.to_thread(AudioSegment.from_file, input_path)
        except Exception as e:
            logger.error("Failed to parse audio: %s", e)
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": f"Failed to parse audio file: {str(e)}. Make sure the format is supported.",
                },
            )

        total_duration_seconds = len(audio) / 1000.0
        logger.info(
            "Audio loaded: duration=%.1fs, channels=%d, sample_width=%d, frame_rate=%d",
            total_duration_seconds,
            audio.channels,
            audio.sample_width,
            audio.frame_rate,
        )

        CHUNK_SIZE_MS = 9 * 60 * 1000  # 9 minutes

        # Split audio into chunks
        chunks = []
        for i in range(0, len(audio), CHUNK_SIZE_MS):
            chunks.append(audio[i : i + CHUNK_SIZE_MS])

        logger.info("Split into %d chunk(s)", len(chunks))

        # Export chunks to temporary files
        chunk_paths = []
        for i, chunk in enumerate(chunks):
            chunk_path = os.path.join(temp_dir, f"chunk_{i}.mp3")
            await asyncio.to_thread(chunk.export, chunk_path, format="mp3")
            chunk_size = os.path.getsize(chunk_path)
            logger.info("Exported chunk %d: %.2f MB", i, chunk_size / 1024 / 1024)
            chunk_paths.append(chunk_path)

        # Free the full audio from memory now that chunks are on disk
        del audio
        del chunks

        # Build a per-request API queue
        api_queue: asyncio.Queue = asyncio.Queue()
        for url in API_ENDPOINTS:
            api_queue.put_nowait(url)

        # Send concurrently with retry, preserving index order
        tasks = [
            transcribe_chunk_with_retry(path, i, "chunk.mp3", api_queue)
            for i, path in enumerate(chunk_paths)
        ]

        logger.info("Sending %d chunk(s) to %d API endpoint(s) ...", len(tasks), len(API_ENDPOINTS))
        responses = await asyncio.gather(*tasks, return_exceptions=True)

        # Check if any exceptions occurred during requests
        errors = []
        for idx, r in enumerate(responses):
            if isinstance(r, Exception):
                errors.append(f"Chunk {idx}: {str(r)}")
                logger.error("Chunk %d returned exception: %s", idx, r)
            elif isinstance(r, dict) and r.get("success") is False:
                errors.append(f"Chunk {idx}: {r.get('error')}")
                logger.error("Chunk %d returned error: %s", idx, r.get('error'))

        if errors:
            return JSONResponse(
                status_code=502,
                content={"success": False, "errors": errors},
            )

        # Merge responses correctly
        final_response = merge_responses(responses, total_duration_seconds)
        logger.info("Transcription complete – returning merged response")

        return final_response


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8080)
