# My Voice Agent (JARVIS)
FastAPI-based personal voice agent with OpenAI/Gemini/Grok routing, ElevenLabs TTS, and Home Assistant control.
## Local run
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8787 --reload
