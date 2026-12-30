# Chinook kernel goldens

Each subdirectory is one case:

- `query.sql`: a query as a model may write it
- `expected.sql`: exactly what the kernel writes from it, and runs
- `case.json`: the question, and the first rows or the error codes to expect

These protect the **kernel**, not the live planner. Execution accuracy (question → rows vs reference SQL) is:

```bash
python -m secure_query.evals.run --split holdout --provider ollama
```

Goldens only:

```bash
pytest tests/test_chinook_evals.py -q
```
