"""Quick test script to send the audio file to the local transcription API."""
import requests
import time
import json

FILE_PATH = r"c:\Users\Ashutosh Mishra\Desktop\whipher\88mayank 2026-03-26 01-00-07.m4a"
API_URL = "http://localhost:8080/transcribe"

print(f"Uploading {FILE_PATH} ...")
start = time.time()

try:
    with open(FILE_PATH, "rb") as f:
        resp = requests.post(API_URL, files={"file": ("test.m4a", f, "audio/mp4")}, timeout=900)
    elapsed = time.time() - start
    print(f"\nStatus: {resp.status_code}  ({elapsed:.1f}s)")
    try:
        data = resp.json()
        with open("result.json", "w", encoding="utf-8") as out_f:
            json.dump(data, out_f, indent=2, ensure_ascii=False)
        print("Successfully saved response to result.json")
    except Exception as e:
        print(f"Failed to parse JSON: {e}")
        with open("result.txt", "w", encoding="utf-8") as out_f:
            out_f.write(resp.text)
        print("Successfully saved raw response to result.txt")
except Exception as e:
    print(f"ERROR: {e}")
