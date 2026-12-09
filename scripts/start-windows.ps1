$root = Split-Path -Parent $PSScriptRoot
Write-Host '1. Install backend: .\backend\.venv\Scripts\python.exe -m pip install -r .\backend\requirements.txt'
Write-Host '2. Backend: cd backend; .\.venv\Scripts\uvicorn.exe app.main:app --reload'
Write-Host '3. Frontend: cd frontend; npm install; npm run dev'
Write-Host 'Open http://localhost:5173'
