import os
import asyncio
import tempfile
import httpx
from fastapi import FastAPI, File, UploadFile
from pydub import AudioSegment

app = FastAPI()

API_ENDPOINTS = [
    "https://transcribe2api-gbnm.onrender.com/transcribe",
    "https://transcribe2api-3352.onrender.com/transcribe",
    "https://transcribe2api-6jv9.onrender.com/transcribe",
    "https://transcribe2api.onrender.com/transcribe",
    "https://transcribe2api-7vu1.onrender.com/transcribe",
    "https://transcribe2api-clg9.onrender.com/transcribe"
]

api_queue = asyncio.Queue()
for url in API_ENDPOINTS:
    api_queue.put_nowait(url)

async def transcribe_chunk(chunk_path: str, chunk_index: int, filename: str) -> dict:
    """Send a chunk to an available API from the queue."""
    url = await api_queue.get()
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            with open(chunk_path, "rb") as f:
                # Provide a generic filename for the chunk
                files = {"file": (f"{chunk_index}_{filename}", f, "audio/mpeg")}
                response = await client.post(url, files=files)
                response.raise_for_status()
                return response.json()
    finally:
        # Always put the URL back so another chunk can use it
        await api_queue.put(url)

def merge_responses(responses: list, total_duration_seconds: float) -> dict:
    """Merge transcription responses, offsetting timestamps."""
    if not responses:
        return {}

    # Deep copy or mutate the first response as the base
    base_resp = responses[0]
    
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
        words = transcription.get("words", [])
        for w in words:
            if "start" in w and w["start"] is not None:
                w["start"] += offset
            if "end" in w and w["end"] is not None:
                w["end"] += offset
            merged_words.append(w)
            
        # Merge segments
        segments = transcription.get("segments", [])
        for s in segments:
            if "start" in s and s["start"] is not None:
                s["start"] += offset
            if "end" in s and s["end"] is not None:
                s["end"] += offset
            # Offset words inside segments
            seg_words = s.get("words", [])
            for w in seg_words:
                if "start" in w and w["start"] is not None:
                    w["start"] += offset
                if "end" in w and w["end"] is not None:
                    w["end"] += offset
            merged_segments.append(s)

    # Update base response with merged data
    if "full_response" in base_resp and "data" in base_resp["full_response"]:
        data = base_resp["full_response"]["data"]
        data["file_duration"] = total_duration_seconds
        
        if "transcription" in data:
            data["transcription"]["text"] = " ".join(merged_text)
            data["transcription"]["words"] = merged_words
            data["transcription"]["segments"] = merged_segments
        
    return base_resp

@app.post("/transcribe")
async def transcribe(file: UploadFile = File(...)):
    """Unified transcription endpoint."""
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = os.path.join(temp_dir, file.filename or "audio_file")
        with open(input_path, "wb") as f:
            f.write(await file.read())
            
        # Load audio using pydub
        try:
            audio = AudioSegment.from_file(input_path)
        except Exception as e:
            return {"success": False, "error": f"Failed to parse audio file: {str(e)}. Make sure FFmpeg is installed."}
            
        total_duration_seconds = len(audio) / 1000.0
        CHUNK_SIZE_MS = 9 * 60 * 1000  # 9 minutes
        
        # Split audio into chunks
        chunks = []
        for i in range(0, len(audio), CHUNK_SIZE_MS):
            chunks.append(audio[i:i + CHUNK_SIZE_MS])
            
        # Export chunks to temporary files
        chunk_paths = []
        for i, chunk in enumerate(chunks):
            chunk_path = os.path.join(temp_dir, f"chunk_{i}.mp3")
            chunk.export(chunk_path, format="mp3")
            chunk_paths.append(chunk_path)
            
        # Send concurrently, preserving index order
        tasks = [
            transcribe_chunk(path, i, "chunk.mp3")
            for i, path in enumerate(chunk_paths)
        ]
        
        responses = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Check if any exceptions occurred during requests
        for r in responses:
            if isinstance(r, Exception):
                return {"success": False, "error": f"API request failed: {str(r)}"}
                
        # Merge responses correctly
        final_response = merge_responses(responses, total_duration_seconds)
        
        return final_response

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8080)
