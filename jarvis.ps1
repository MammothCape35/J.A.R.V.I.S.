# jarvis.ps1
Write-Host "🚀 Starting JARVIS Voice Agent..." -ForegroundColor Cyan
cd "C:\Users\Jesus\Documents\my-voice-agent"
.\.venv\Scripts\Activate.ps1
uvicorn main:app --reload --host 0.0.0.0 --port 8787