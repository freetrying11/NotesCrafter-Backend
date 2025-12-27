Run locally (PowerShell):

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
pip install -e .

uvicorn app.main:app --reload --port 8000

API docs: http://localhost:8000/docs
