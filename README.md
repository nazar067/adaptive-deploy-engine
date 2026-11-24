# AdaptiveDeploy Engine

Python/FastAPI, окремий сервіс із Unix socket `/run/adaptive-engine/engine.sock`. Планувальник у `planner.py`, перевірки конфігурації у `model.py`, оркестратор/rollback/API у `main.py`, root-owned runner (запускається під окремими workload UID) у `worker.py`. Конфігурація й інсталятор у `config.example.json`, `ops/`.

```bash
python -m pip install -r requirements.txt
python -m pip install httpx
python -m unittest discover -s tests -v
```
