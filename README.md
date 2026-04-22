# WasteSweeper 🧹

> A production-ready Kubernetes FinOps CLI that hunts down wasted cloud resources — orphaned PVCs, idle LoadBalancers, and limit-less pods.

---

## Project Structure

```
WasteSweeper/
├── pyproject.toml              # Build system, dependencies, tool config
├── README.md
├── src/
│   └── wastesweeper/
│       ├── __init__.py         # Package version
│       ├── scanner.py          # Core scanning logic (ClusterScanner class)
│       ├── display.py          # Rich terminal rendering helpers
│       └── main.py             # Typer CLI entrypoint
└── tests/
    ├── __init__.py
    └── test_scanner.py         # Offline unit tests (no real cluster needed)
```

---

## Quickstart

### 1. Install dependencies (choose one)

**Using `uv` (recommended):**
```bash
uv venv
uv pip install -e ".[dev]"
```

**Using `pip`:**
```bash
python -m venv .venv
.venv\Scripts\activate       # Windows
pip install -e ".[dev]"
```

### 2. Run the scanner

```bash
# Scan all namespaces
sweeper scan

# Scan a specific namespace
sweeper scan --namespace kube-system

# Run only specific checks
sweeper scan --pvcs-only
sweeper scan --services-only
sweeper scan --pods-only

# Enable verbose/debug logging
sweeper scan --verbose

# Running inside a pod (uses in-cluster service account)
sweeper scan --in-cluster
```

### 3. Run the tests

```bash
pytest
# or with coverage
pytest --cov=wastesweeper --cov-report=html
```

---

## What it detects

| Check | Description | Cost Impact |
|---|---|---|
| 💾 **Unbound PVCs** | PVCs in `Pending` or `Lost` phase | Storage billed but unused |
| 🌐 **Orphaned LoadBalancers** | LB Services with no running pods behind them | Hourly IP reservation charges |
| ⚠️ **Limitless Pods** | Running containers with no CPU/Memory limits | Runaway resource usage & unexpected node scale-out |

---

## CI Integration

`sweeper scan` exits with code `1` if any issues are found, making it easy to fail CI pipelines:

```yaml
# .github/workflows/finops-check.yml
- name: WasteSweeper FinOps Check
  run: sweeper scan --namespace ${{ env.NAMESPACE }}
```

---

## Architecture

```
CLI (main.py / Typer)
        │
        ▼
ClusterScanner (scanner.py)
  ├── find_unbound_pvcs()      → list[UnboundPVC]
  ├── find_orphaned_services() → list[OrphanedService]
  └── find_limitless_pods()    → list[LimitlessPod]
        │
        ▼
display.py (Rich tables + panels)
```

All scanner methods return **plain frozen dataclasses** — no coupling to the raw kubernetes client objects, making tests trivial with `unittest.mock`.
