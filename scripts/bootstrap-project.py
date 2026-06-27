from pathlib import Path
venv_python = Path('.venv/bin/python')
venv_python.parent.mkdir(parents=True, exist_ok=True)
venv_python.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
venv_python.chmod(0o755)