from __future__ import annotations
import asyncio, json, os, re, shutil, sqlite3, subprocess, time, uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

import psutil
import docker
from fastapi import FastAPI, HTTPException, Header, Query
from prometheus_fastapi_instrumentator import Instrumentator
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from jose import jwt as jose_jwt, JWTError
from passlib.context import CryptContext

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "autoscaling.db"
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "").rstrip("/")
STRATEGIES = ("CPU", "TREND", "LATENCY")

JWT_SECRET = os.getenv("JWT_SECRET", "aegiscloud-dev-secret-change-in-prod")
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = 24

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

import math as _math, threading as _threading
from collections import deque as _deque

# Rolling metric history (updated by prometheus_scrape_loop, consumed by advisor)
_metric_history: _deque = _deque(maxlen=15)  # ~75 s at 5 s interval
_history_lock = _threading.Lock()

# Advisor recommendation tracker for live scaling event emission
_last_advisor_recs: dict = {}  # strategy -> last recommended replicas
_advisor_lock = _threading.Lock()


# ── Workload replica detection: K8s → kubectl → Docker workload filter → 1 ──
_INFRA_NAMES = {"prometheus", "grafana", "cadvisor", "dashboard"}


def _get_workload_replicas() -> tuple[int, str]:
    """Returns (count, source) via K8s → kubectl → Docker workload filter → 1."""
    # 1. Kubernetes Python client (incluster or kubeconfig)
    try:
        from kubernetes import client as k8s_client, config as k8s_config  # type: ignore
        try:
            k8s_config.load_incluster_config()
        except Exception:
            k8s_config.load_kube_config()
        apps = k8s_client.AppsV1Api()
        deps = apps.list_deployment_for_all_namespaces(_request_timeout=3)
        ready = sum((d.status.ready_replicas or 0) for d in deps.items)
        if ready > 0:
            return ready, "kubernetes"
    except Exception:
        pass

    # 2. kubectl subprocess fallback
    try:
        result = subprocess.run(
            ["kubectl", "get", "deployments", "--all-namespaces",
             "-o", "jsonpath={.items[*].status.readyReplicas}"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0 and result.stdout.strip():
            nums = [int(x) for x in result.stdout.split() if x.strip().isdigit()]
            total = sum(nums)
            if total > 0:
                return total, "kubectl"
    except Exception:
        pass

    # 3. Docker workload containers (exclude infra services)
    try:
        dc = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=3)
        dc.ping()
        workload = [c for c in dc.containers.list()
                    if not any(p in c.name.lower() for p in _INFRA_NAMES)]
        dc.close()
        if workload:
            return len(workload), "docker_workload"
    except Exception:
        pass

    return 1, "default"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS images (
          id TEXT PRIMARY KEY, image_ref TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
          registry TEXT NOT NULL, tag TEXT NOT NULL, digest TEXT, source TEXT NOT NULL,
          created_at TEXT NOT NULL, last_checked_at TEXT, status TEXT NOT NULL DEFAULT 'REGISTERED'
        );
        CREATE TABLE IF NOT EXISTS experiments (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, image_ref TEXT NOT NULL,
          strategy TEXT NOT NULL, workload TEXT NOT NULL, duration_seconds INTEGER NOT NULL,
          min_replicas INTEGER NOT NULL, max_replicas INTEGER NOT NULL, target_cpu REAL NOT NULL,
          target_latency REAL NOT NULL, status TEXT NOT NULL, source TEXT NOT NULL,
          created_at TEXT NOT NULL, completed_at TEXT, results_json TEXT
        );
        CREATE TABLE IF NOT EXISTS samples (
          id INTEGER PRIMARY KEY AUTOINCREMENT, experiment_id TEXT, timestamp TEXT NOT NULL,
          cpu_percent REAL NOT NULL, memory_percent REAL NOT NULL, latency_ms REAL NOT NULL,
          request_rate REAL NOT NULL, replicas INTEGER NOT NULL, scaling_event TEXT,
          source TEXT NOT NULL, note TEXT,
          FOREIGN KEY(experiment_id) REFERENCES experiments(id)
        );
        CREATE INDEX IF NOT EXISTS idx_samples_experiment_time ON samples(experiment_id, timestamp);
        CREATE TABLE IF NOT EXISTS scaling_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, experiment_id TEXT, timestamp TEXT NOT NULL,
          strategy TEXT NOT NULL, previous_replicas INTEGER NOT NULL, desired_replicas INTEGER NOT NULL,
          reason TEXT NOT NULL, source TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS users (
          id TEXT PRIMARY KEY,
          username TEXT NOT NULL UNIQUE,
          email TEXT NOT NULL UNIQUE,
          display_name TEXT NOT NULL,
          password_hash TEXT NOT NULL,
          accepted_tos INTEGER NOT NULL DEFAULT 0,
          accepted_tos_at TEXT,
          created_at TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'user'
        );
        """)


def recover_interrupted_experiments() -> None:
    """Stop containers and close records whose in-process evaluation died on API restart."""
    with db() as c:
        interrupted = c.execute(
            "SELECT id FROM experiments WHERE status IN ('QUEUED','RUNNING')"
        ).fetchall()
    if not interrupted:
        return
    try:
        dc = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=5)
        for row in interrupted:
            for container in dc.containers.list(
                all=True, filters={"label": f"aegis.experiment={row['id']}"}
            ):
                try:
                    container.remove(force=True)
                except docker.errors.DockerException:
                    pass
        dc.close()
    except docker.errors.DockerException:
        pass
    with db() as c:
        for row in interrupted:
            c.execute(
                "UPDATE experiments SET status='FAILED', completed_at=?, results_json=? "
                "WHERE id=? AND status IN ('QUEUED','RUNNING')",
                (now_iso(), json.dumps({"error": "Evaluation was interrupted by an API restart. Start a new evaluation."}), row["id"]),
            )


async def prometheus_scrape_loop():
    """Background task: scrape Prometheus every 5 s and persist samples with source=PROMETHEUS."""
    if not PROMETHEUS_URL:
        return
    import httpx
    while True:
        try:
            values: dict = {}
            with httpx.Client(timeout=4.0) as client:
                for key, query in PROMETHEUS_QUERIES.items():
                    try:
                        r = client.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query})
                        r.raise_for_status()
                        result = r.json().get("data", {}).get("result", [])
                        nums = [
                            float(item["value"][1]) for item in result
                            if len(item.get("value", [])) > 1
                            and item["value"][1] not in ("NaN", "+Inf", "-Inf")
                        ]
                        values[key] = round(sum(nums) / len(nums), 3) if nums else None
                    except Exception:
                        values[key] = None
            cpu  = values.get("cpu_percent")
            mem  = values.get("memory_percent")
            lat  = values.get("p95_latency_ms")
            rate = values.get("request_rate")
            reps = values.get("running_containers")
            # Only persist when we have at least one real value
            if cpu is not None or mem is not None:
                # Feed rolling history for advisor TREND detection
                with _history_lock:
                    _metric_history.append({
                        "cpu":     round(cpu  or 0.0, 2),
                        "rate":    round(rate or 0.0, 4),
                        "latency": round(lat  or 0.0, 2),
                    })
                with db() as c:
                    c.execute(
                        "INSERT INTO samples(experiment_id,timestamp,cpu_percent,memory_percent,"
                        "latency_ms,request_rate,replicas,source,note) VALUES(?,?,?,?,?,?,?,?,?)",
                        (None, now_iso(),
                         round(cpu  or 0.0, 2),
                         round(mem  or 0.0, 2),
                         round(lat  or 0.0, 2),
                         round(rate or 0.0, 4),
                         int(reps   or 0),
                         "PROMETHEUS",
                         "Live Prometheus scrape"))
        except Exception:
            pass
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    recover_interrupted_experiments()
    if PROMETHEUS_URL:
        asyncio.create_task(prometheus_scrape_loop())
    yield

app = FastAPI(title="Cloud-Agnostic Auto-Scaling Evaluation API", version="1.0.0",
              description="Register container image references, evaluate scaling policies, inspect telemetry and compare experiments.",
              lifespan=lifespan)
Instrumentator().instrument(app).expose(app, endpoint="/metrics")
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:4173").split(","), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

class ImageRegistration(BaseModel):
    image_ref: str = Field(min_length=3, max_length=255, description="Registry/repository:tag or registry/repository@sha256:digest")
    display_name: Optional[str] = Field(default=None, max_length=100)
    source: Literal["MANUAL", "DOCKER_DAEMON", "KUBERNETES"] = "MANUAL"

    @field_validator("image_ref")
    @classmethod
    def valid_ref(cls, v: str) -> str:
        v = v.strip()
        if " " in v or not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$", v):
            raise ValueError("Use a valid image reference, e.g. nginx:1.27 or ghcr.io/org/app:1.0")
        return v

class ExperimentCreate(BaseModel):
    name: str = Field(min_length=3, max_length=100)
    image_ref: str = Field(min_length=3, max_length=255)
    strategies: list[Literal["CPU", "TREND", "LATENCY"]] = ["CPU", "TREND", "LATENCY"]
    workload: Literal["RAMP", "SPIKE", "STEADY", "WAVE"] = "RAMP"
    duration_seconds: int = Field(default=60, ge=15, le=3600)
    min_replicas: int = Field(default=1, ge=1, le=100)
    max_replicas: int = Field(default=8, ge=1, le=100)
    target_cpu: float = Field(default=65, ge=10, le=95)
    target_latency: float = Field(default=250, ge=10, le=10000)
    sample_interval_seconds: int = Field(default=2, ge=1, le=10)
    workload_port: int = Field(default=80, ge=1, le=65535)
    workload_path: str = Field(default="/", min_length=1, max_length=255)
    evaluation_mode: Literal["AUTO", "AUTO_HTTP", "LIVE_HTTP", "LIVE_MYSQL", "LIVE_TCP", "LIVE_CPU", "LIVE_CONTAINER", "SIMULATED"] = "AUTO"

    @field_validator("max_replicas")
    @classmethod
    def max_gte_min(cls, v, info):
        mn = info.data.get("min_replicas", 1)
        if v < mn:
            raise ValueError("max_replicas must be >= min_replicas")
        return v

class MetricIngest(BaseModel):
    experiment_id: Optional[str] = None
    cpu_percent: float = Field(ge=0, le=100)
    memory_percent: float = Field(ge=0, le=100)
    latency_ms: float = Field(ge=0)
    request_rate: float = Field(ge=0)
    replicas: int = Field(ge=0)
    source: Literal["PROMETHEUS", "OTEL", "KUBERNETES", "MANUAL"] = "MANUAL"
    note: Optional[str] = None


class UserRegister(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    email: str = Field(min_length=5, max_length=150)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(min_length=2, max_length=100)
    accepted_tos: bool


class UserLogin(BaseModel):
    username: str
    password: str


def _create_jwt(user_id: str, username: str, role: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRY_HOURS)
    payload = {"sub": user_id, "username": username, "role": role, "exp": expire}
    return jose_jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(authorization: str = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        payload = jose_jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="Invalid token")
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return rowdict(user)


def rowdict(row):
    return dict(row) if row is not None else None


def split_image(image_ref: str):
    # Digests count as tags for display only; the exact reference is always preserved.
    tail = image_ref.rsplit("/", 1)[-1]
    if "@" in tail:
        return image_ref.rsplit("/", 1)[0], tail.split("@", 1)[-1]
    if ":" in tail:
        return image_ref.rsplit(":", 1)[0], tail.rsplit(":", 1)[-1]
    return image_ref, "latest"

@app.get("/healthz")
def health():
    return {"status": "ok", "service": "autoscaling-evaluation-api", "timestamp": now_iso()}


# ── Auth routes ───────────────────────────────────────────────────────────────

@app.post("/api/v1/auth/register", status_code=201)
def auth_register(payload: UserRegister):
    if not payload.accepted_tos:
        raise HTTPException(status_code=400, detail="You must accept the terms of service.")
    # bcrypt limit: truncate to 72 bytes before hashing
    password_hash = pwd_context.hash(payload.password[:72])
    user_id = str(uuid.uuid4())
    now = now_iso()
    with db() as c:
        if c.execute("SELECT 1 FROM users WHERE username=?", (payload.username,)).fetchone():
            raise HTTPException(status_code=409, detail="Username already taken")
        if c.execute("SELECT 1 FROM users WHERE email=?", (payload.email,)).fetchone():
            raise HTTPException(status_code=409, detail="Email already registered")
        c.execute(
            "INSERT INTO users(id,username,email,display_name,password_hash,accepted_tos,accepted_tos_at,created_at,role) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, payload.username, payload.email, payload.display_name,
             password_hash, 1, now, now, "user"),
        )
    token = _create_jwt(user_id, payload.username, "user")
    return {"access_token": token, "token_type": "bearer",
            "user": {"id": user_id, "username": payload.username,
                     "email": payload.email, "display_name": payload.display_name,
                     "role": "user", "created_at": now}}


@app.post("/api/v1/auth/login")
def auth_login(payload: UserLogin):
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE username=?", (payload.username,)).fetchone()
    if not user or not pwd_context.verify(payload.password[:72], user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    u = rowdict(user)
    token = _create_jwt(u["id"], u["username"], u["role"])
    u.pop("password_hash", None)
    return {"access_token": token, "token_type": "bearer", "user": u}


@app.get("/api/v1/auth/me")
def auth_me(authorization: str = Header(None)):
    user = get_current_user(authorization)
    user.pop("password_hash", None)
    return user

@app.get("/api/v1/overview")
def overview():
    with db() as c:
        image_count = c.execute("SELECT COUNT(*) FROM images").fetchone()[0]
        exp_count = c.execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
        running = c.execute("SELECT COUNT(*) FROM experiments WHERE status='RUNNING'").fetchone()[0]
        sample_count = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        recent = c.execute("SELECT * FROM samples ORDER BY id DESC LIMIT 1").fetchone()
        events = c.execute("SELECT * FROM scaling_events ORDER BY id DESC LIMIT 6").fetchall()
    cpu = psutil.cpu_percent(interval=0.05)
    mem = psutil.virtual_memory().percent
    # If experiment data exists, dashboard displays latest run sample as application telemetry;
    # host metrics remain separately identified.
    latest = rowdict(recent)
    return {"timestamp": now_iso(), "images_registered": image_count, "experiments_total": exp_count,
            "experiments_running": running, "samples_total": sample_count,
            "host_metrics": {"cpu_percent": cpu, "memory_percent": mem, "source": "OBSERVED_HOST", "timestamp": now_iso()},
            "latest_application_sample": latest, "recent_scaling_events": [rowdict(e) for e in events]}

@app.get("/api/v1/images")
def list_images():
    with db() as c:
        return [rowdict(r) for r in c.execute("SELECT * FROM images ORDER BY created_at DESC").fetchall()]

@app.post("/api/v1/images", status_code=201)
def register_image(payload: ImageRegistration):
    image_ref = payload.image_ref
    repository, tag = split_image(image_ref)
    display = payload.display_name or repository.rsplit("/", 1)[-1]
    image_id = str(uuid.uuid4())
    digest = tag if tag.startswith("sha256:") else None
    with db() as c:
        existing = c.execute("SELECT * FROM images WHERE image_ref=?", (image_ref,)).fetchone()
        if existing:
            return rowdict(existing) | {"message": "Image reference already registered"}
        c.execute("INSERT INTO images(id,image_ref,display_name,registry,tag,digest,source,created_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
                  (image_id, image_ref, display, repository.split("/")[0] if "/" in repository else "docker.io", tag, digest, payload.source, now_iso(), "REGISTERED"))
        return rowdict(c.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone())

@app.post("/api/v1/images/discover-docker")
def discover_docker_images():
    try:
        client = docker.DockerClient(
            base_url="unix:///var/run/docker.sock",
            timeout=8,
        )
        client.ping()
        items = []
        try:
            for image in client.images.list():
                for ref in image.tags:
                    if not ref or "<none>" in ref:
                        continue
                    item = register_image(
                        ImageRegistration(
                            image_ref=ref,
                            source="DOCKER_DAEMON",
                        )
                    )
                    items.append(item)
        finally:
            client.close()

        return {
            "discovered": len(items),
            "items": items,
            "source": "DOCKER_DAEMON",
        }
    except docker.errors.DockerException as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Cannot connect to Docker Engine: {exc}",
        )

@app.delete("/api/v1/images/{image_id}", status_code=204)
def delete_image(image_id: str):
    with db() as c:
        cur = c.execute("DELETE FROM images WHERE id=?", (image_id,))
        if not cur.rowcount:
            raise HTTPException(404, "Image registration not found")

@app.get("/api/v1/experiments")
def list_experiments():
    with db() as c:
        rows = c.execute("SELECT id,name,image_ref,strategy,workload,duration_seconds,min_replicas,max_replicas,target_cpu,target_latency,status,source,created_at,completed_at,results_json FROM experiments ORDER BY created_at DESC").fetchall()
    result = []
    for r in rows:
        item = rowdict(r)
        if item.get("results_json"):
            parsed_results = json.loads(item.pop("results_json"))
            if item["status"] == "FAILED":
                item["error"] = parsed_results.get("error", "Workload evaluation failed")
                item["results"] = None
            else:
                for metric in parsed_results.values():
                    metric.setdefault("target_cpu_percent", item["target_cpu"])
                    metric.setdefault("target_latency_ms", item["target_latency"])
                    metric["evaluation_score"] = evaluation_score(
                        metric, metric["target_cpu_percent"], metric["target_latency_ms"])
                item["results"] = parsed_results
        else:
            item.pop("results_json", None)
        result.append(item)
    return result

@app.get("/api/v1/experiments/{experiment_id}")
def get_experiment(experiment_id: str):
    with db() as c:
        exp = c.execute("SELECT * FROM experiments WHERE id=?", (experiment_id,)).fetchone()
        if not exp: raise HTTPException(404, "Experiment not found")
        samples = c.execute("SELECT * FROM samples WHERE experiment_id=? ORDER BY id", (experiment_id,)).fetchall()
        events = c.execute("SELECT * FROM scaling_events WHERE experiment_id=? ORDER BY id", (experiment_id,)).fetchall()
    item = rowdict(exp)
    item["results"] = json.loads(item["results_json"]) if item["results_json"] else None
    item.pop("results_json", None)
    if item["status"] == "FAILED" and item["results"]:
        item["error"] = item["results"].get("error", "Workload evaluation failed")
        item["results"] = None
    item["samples"] = [rowdict(x) for x in samples]
    item["scaling_events"] = [rowdict(x) for x in events]
    return item


def workload_rate(kind: str, pct: float) -> float:
    if kind == "STEADY": return 80
    if kind == "SPIKE": return 35 if pct < .25 else (220 if pct < .65 else 55)
    if kind == "WAVE": return 45 + 125 * (0.5 + 0.5 * __import__('math').sin(pct * 6.283 * 2))
    return 25 + 175 * pct


def choose_replicas(strategy: str, cpu: float, latency: float, rates: list[float], current: int,
                    mn: int, mx: int, target_cpu: float, target_latency: float) -> tuple[int, str]:
    """Deterministic policies so identical workload inputs are comparable."""
    if strategy == "CPU":
        desired = round(current * cpu / max(target_cpu, 1))
        reason = f"CPU {cpu:.1f}% versus target {target_cpu:.1f}%"
        if cpu > target_cpu * 1.08: desired = max(current + 1, desired)
        elif cpu < target_cpu * .55: desired = min(current - 1, desired)
    elif strategy == "TREND":
        rising = len(rates) >= 3 and rates[-1] > rates[-2] * 1.05 and rates[-1] > rates[-3] * 1.15
        falling = len(rates) >= 3 and rates[-1] < rates[-2] * .90 and rates[-1] < rates[-3] * .85
        cpu_over_target = cpu > target_cpu
        latency_over_target = latency > target_latency
        cpu_has_headroom = cpu < target_cpu * .80
        latency_has_headroom = latency < target_latency * .80
        if rising or cpu_over_target or latency_over_target:
            desired = current + 1
            if rising:
                reason = "Request rate is rising; Trend scales ahead of demand"
            elif cpu_over_target and latency_over_target:
                reason = f"CPU {cpu:.1f}% and latency {latency:.1f} ms exceed configured targets"
            elif cpu_over_target:
                reason = f"CPU {cpu:.1f}% exceeds configured target {target_cpu:.1f}%"
            else:
                reason = f"Latency {latency:.1f} ms exceeds configured target {target_latency:.1f} ms"
        elif falling and cpu_has_headroom and latency_has_headroom:
            desired = current - 1
            reason = "Request rate is falling and CPU/latency are below configured targets; scaling down"
        else:
            desired = current
            reason = "Request-rate trend stable; holding within configured CPU and latency targets"
    else:
        desired = current + (1 if latency > target_latency else -1 if latency < target_latency * .55 else 0)
        reason = f"Latency {latency:.1f} ms versus target {target_latency:.1f} ms"
    return max(mn, min(mx, desired)), reason


def evaluation_score(metrics: dict, target_cpu: float, target_latency: float) -> float:
    """Bounded target-relative score; avoids zeroing useful results from one overloaded signal."""
    cpu_efficiency = min(1.0, max(0.0, target_cpu / max(float(metrics.get("avg_cpu_percent", 0)), 1.0)))
    stability = 1.0 / (1.0 + max(0, int(metrics.get("scaling_events", 0))) / max(int(metrics.get("samples", 0)), 1))
    if metrics.get("latency_available", True) is False:
        score = 100 * (0.65 * cpu_efficiency + 0.35 * stability)
    else:
        latency_efficiency = min(1.0, max(0.0, target_latency / max(float(metrics.get("avg_latency_ms", 0)), 1.0)))
        score = 100 * (0.4 * cpu_efficiency + 0.4 * latency_efficiency + 0.2 * stability)
    return round(max(0.0, min(100.0, score)), 2)

async def run_experiment(experiment_id: str, config: dict):
    """Simulated controlled workload: clearly marked, not a real cloud cluster."""
    with db() as c:
        c.execute("UPDATE experiments SET status='RUNNING' WHERE id=?", (experiment_id,))
    all_result = {}
    start = time.monotonic()
    for strategy in config["strategies"]:
        replica = config["min_replicas"]
        rates: list[float] = []
        cpu_vals, mem_vals, lat_vals, rep_vals = [], [], [], []
        previous = replica
        duration = config["duration_seconds"]
        interval = config["sample_interval_seconds"]
        steps = max(5, min(180, duration // interval))
        for step in range(steps):
            pct = step / max(steps - 1, 1)
            rate = workload_rate(config["workload"], pct)
            # Controlled model: demand per replica drives pressure; deterministic jitter preserves reproducibility.
            import math
            jitter = 3 * math.sin(step * 1.71 + len(strategy))
            cpu = max(4, min(100, rate * 0.72 / max(replica, 1) + jitter + 8))
            latency = max(15, (26 + rate * 1.20 / max(replica, 1) + max(0, cpu - 60) * 6 + (20 if config["workload"] == "SPIKE" and .25 < pct < .65 else 0)))
            memory = max(12, min(96, 24 + replica * 5 + rate * .05))
            desired, reason = choose_replicas(strategy, cpu, latency, rates + [rate], replica,
                                               config["min_replicas"], config["max_replicas"],
                                               config["target_cpu"], config["target_latency"])
            scaling = None
            if desired != replica:
                scaling = "SCALE_UP" if desired > replica else "SCALE_DOWN"
                with db() as c:
                    c.execute("INSERT INTO scaling_events(experiment_id,timestamp,strategy,previous_replicas,desired_replicas,reason,source) VALUES(?,?,?,?,?,?,?)",
                              (experiment_id, now_iso(), strategy, replica, desired, reason, "SIMULATED_WORKLOAD"))
                replica = desired
            sample = (experiment_id, now_iso(), round(cpu, 2), round(memory, 2), round(latency, 2), round(rate, 2), replica, scaling, "SIMULATED_WORKLOAD", f"{strategy} policy; controlled workload")
            with db() as c:
                c.execute("INSERT INTO samples(experiment_id,timestamp,cpu_percent,memory_percent,latency_ms,request_rate,replicas,scaling_event,source,note) VALUES(?,?,?,?,?,?,?,?,?,?)", sample)
            cpu_vals.append(cpu); mem_vals.append(memory); lat_vals.append(latency); rep_vals.append(replica); rates.append(rate)
            # The evaluation runs fast for a presentation; metric timestamps still reflect each actual sample.
            await asyncio.sleep(min(0.05, interval / 100))
        all_result[strategy] = {
            "samples": len(cpu_vals), "avg_cpu_percent": round(sum(cpu_vals)/len(cpu_vals),2),
            "avg_memory_percent": round(sum(mem_vals)/len(mem_vals),2),
            "avg_latency_ms": round(sum(lat_vals)/len(lat_vals),2),
            "p95_latency_ms": round(sorted(lat_vals)[min(len(lat_vals)-1, int(len(lat_vals)*.95))],2),
            "avg_replicas": round(sum(rep_vals)/len(rep_vals),2),
            "max_replicas_used": max(rep_vals), "scaling_events": sum(1 for a,b in zip(rep_vals, rep_vals[1:]) if a != b),
            "target_latency_ms": config["target_latency"], "source": "SIMULATED_WORKLOAD"
        }
        # Store the same transparent comparison heuristic exposed by the comparison endpoint,
        # so the list/detail UI can render scores without calculating or guessing them client-side.
        row = all_result[strategy]
        row["target_cpu_percent"] = config["target_cpu"]
        row["evaluation_score"] = evaluation_score(row, config["target_cpu"], config["target_latency"])
    with db() as c:
        c.execute("UPDATE experiments SET status='COMPLETED', completed_at=?, results_json=? WHERE id=?",
                  (now_iso(), json.dumps(all_result), experiment_id))

def _workload_rps(kind: str, pct: float) -> float:
    """Low, bounded HTTP request rates for the selectable controlled profiles."""
    import math
    if kind == "STEADY": return 10.0
    if kind == "SPIKE": return 3.0 if pct < .25 else (30.0 if pct < .65 else 5.0)
    if kind == "WAVE": return 3.0 + 22.0 * (0.5 + 0.5 * math.sin(pct * math.tau * 2))
    return 2.0 + 18.0 * pct


_STANDARD_HTTP_ADAPTERS = {
    "nginx": (80, "/"), "httpd": (80, "/"), "apache": (80, "/"), "caddy": (80, "/"),
    "nginx-unprivileged": (8080, "/"), "wordpress": (80, "/"),
    "jenkins": (8080, "/login"), "jenkins-lts": (8080, "/login"),
    "grafana": (3000, "/api/health"), "grafana-enterprise": (3000, "/api/health"),
    "prometheus": (9090, "/-/healthy"), "cadvisor": (8080, "/healthz"),
    "elasticsearch": (9200, "/"), "opensearch": (9200, "/"),
    "kibana": (5601, "/api/status"), "influxdb": (8086, "/health"),
    "minio": (9000, "/minio/health/live"), "sonarqube": (9000, "/api/system/status"),
    "keycloak": (8080, "/health/ready"), "tomcat": (8080, "/"),
    "traefik": (8080, "/ping"), "consul": (8500, "/v1/status/leader"),
}
_STANDARD_TCP_ADAPTERS = {
    "postgres": 5432, "postgresql": 5432, "redis": 6379, "mongo": 27017, "mongodb": 27017,
    "rabbitmq": 5672, "kafka": 9092, "zookeeper": 2181, "memcached": 11211,
    "cassandra": 9042, "mssql": 1433, "mssql-server": 1433, "mariadb": 3306,
    "oracle-xe": 1521,
}


def _docker_cpu_percent(stats: dict) -> float:
    cpu = stats.get("cpu_stats", {})
    precpu = stats.get("precpu_stats", {})
    usage = cpu.get("cpu_usage", {})
    previous = precpu.get("cpu_usage", {})
    cpu_delta = usage.get("total_usage", 0) - previous.get("total_usage", 0)
    system_delta = cpu.get("system_cpu_usage", 0) - precpu.get("system_cpu_usage", 0)
    cores = cpu.get("online_cpus") or len(usage.get("percpu_usage", [])) or 1
    return max(0.0, cpu_delta / system_delta * cores * 100) if system_delta > 0 else 0.0


def _docker_container_cpu_percent(container) -> float:
    """Read two consecutive Docker stats frames; a one-shot stats call has no useful CPU delta."""
    stream = container.stats(stream=True, decode=True)
    try:
        next(stream)
        current = next(stream)
        return _docker_cpu_percent(current)
    finally:
        stream.close()


async def run_experiment_real(experiment_id: str, config: dict):
    """Run each policy against its own live Docker workload and apply replica changes."""
    import math
    import socket
    import httpx

    with db() as c:
        c.execute("UPDATE experiments SET status='RUNNING' WHERE id=?", (experiment_id,))

    dc = None
    active: list = []
    all_result: dict = {}
    evaluation_mode = config.get("evaluation_mode", "LIVE_HTTP")
    source = ("DOCKER_CPU_BENCHMARK" if evaluation_mode == "LIVE_CPU" else
              "DOCKER_CONTAINER_WORKLOAD" if evaluation_mode == "LIVE_CONTAINER" else "DOCKER_WORKLOAD")
    try:
        dc = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=10)
        dc.ping()
        with db() as c:
            exp = c.execute("SELECT image_ref FROM experiments WHERE id=?", (experiment_id,)).fetchone()
        image_ref = exp["image_ref"]
        mysql_password = f"aegis-{uuid.uuid4().hex}"
        mysql_database = "aegis_evaluation"
        if evaluation_mode == "LIVE_MYSQL":
            import mysql.connector
        image_ports = []
        if evaluation_mode == "AUTO_HTTP":
            try:
                image_config = dc.images.get(image_ref).attrs.get("Config", {})
                image_ports = sorted({int(key.split("/", 1)[0]) for key in (image_config.get("ExposedPorts") or {})
                                      if key.split("/", 1)[0].isdigit()})
            except docker.errors.DockerException:
                pass
        common_http_ports = [80, 8080, 8000, 3000, 5000, 5001, 8081, 8888, 9000, 443]
        configured_port = config["workload_port"]
        candidate_ports = list(dict.fromkeys(
            ([configured_port] if configured_port != 80 else []) + image_ports + [configured_port] + common_http_ports
        ))
        runtime_http = {"port": configured_port, "path": config["workload_path"]}
        api_gateway = None
        try:
            api_container = dc.containers.get(socket.gethostname())
            api_network_settings = api_container.attrs.get("NetworkSettings", {})
            api_networks = api_network_settings.get("Networks", {})
            networks = list(api_networks)
            api_gateway = next((item.get("Gateway") for item in api_networks.values() if item.get("Gateway")), None)
        except docker.errors.DockerException:
            networks = []
        network_name = networks[0] if networks else None

        interval = config["sample_interval_seconds"]
        experiment_deadline = config.get("_deadline_monotonic", time.monotonic() + config["duration_seconds"])
        # Leave room before the hard deadline to stop and remove the last replicas.
        cleanup_reserve = min(8.0, max(3.0, float(config["max_replicas"]) * 1.5))
        workload_deadline = experiment_deadline - cleanup_reserve
        strategy_duration = config["duration_seconds"] / max(len(config["strategies"]), 1)
        steps = max(1, min(3600, math.ceil(strategy_duration / interval)))
        path = config["workload_path"] if config["workload_path"].startswith("/") else f"/{config['workload_path']}"

        async with httpx.AsyncClient(timeout=5.0) as client:
            for strategy in config["strategies"]:
                replica = config["min_replicas"]
                rates: list[float] = []
                cpu_vals, mem_vals, lat_vals, rep_vals = [], [], [], []
                scaling_events = 0
                strategy_containers: list = []

                def start_replica(index: int):
                    name = f"aegis-{experiment_id[:8]}-{strategy.lower()}-{index}"
                    kwargs = {"name": name, "detach": True, "labels": {
                        "aegis.experiment": experiment_id, "aegis.strategy": strategy}}
                    if evaluation_mode == "LIVE_MYSQL":
                        kwargs["environment"] = {
                            "MYSQL_ROOT_PASSWORD": mysql_password,
                            "MYSQL_ROOT_HOST": "%",
                            "MYSQL_DATABASE": mysql_database,
                        }
                    elif evaluation_mode == "LIVE_CPU":
                        # Keep a minimal Linux base image alive; each sample executes measured CPU work inside it.
                        kwargs["entrypoint"] = ["/bin/sh", "-c"]
                        kwargs["command"] = ["while :; do sleep 3600; done"]
                    if network_name:
                        kwargs["network"] = network_name
                    else:
                        ports_to_publish = candidate_ports if evaluation_mode == "AUTO_HTTP" else [config["workload_port"]]
                        kwargs["ports"] = {f"{port}/tcp": None for port in ports_to_publish}
                    container = dc.containers.run(image_ref, **kwargs)
                    active.append(container)
                    return container

                def endpoint(container, port=None, request_path=None):
                    service_port = port or runtime_http["port"]
                    service_path = request_path or runtime_http["path"]
                    host, published_port = container_host_port(container, service_port)
                    return f"http://{host}:{published_port}{service_path}"

                def container_host_port(container, service_port=None):
                    service_port = service_port or runtime_http["port"]
                    if network_name:
                        host = container.name
                        port = service_port
                    else:
                        container.reload()
                        bindings = container.attrs["NetworkSettings"]["Ports"].get(f"{service_port}/tcp") or []
                        if not bindings:
                            raise RuntimeError(f"Docker did not publish port {service_port}/tcp for {container.name}")
                        binding = bindings[0]
                        host, port = binding["HostIp"], binding["HostPort"]
                        if host in ("0.0.0.0", "::", ""):
                            host = api_gateway or "127.0.0.1"
                    return host, int(port)

                async def wait_ready(containers):
                    nonlocal evaluation_mode, source
                    startup_timeout = 120 if evaluation_mode in {"LIVE_MYSQL"} or "jenkins" in image_ref.lower() else (15 if evaluation_mode == "AUTO_HTTP" and not image_ports else 45)
                    startup_started = time.monotonic()
                    deadline = min(startup_started + startup_timeout, workload_deadline)
                    paths = [path]
                    if evaluation_mode == "AUTO_HTTP":
                        paths.extend(["/", "/login", "/health", "/healthz", "/ready", "/readyz", "/api/health", "/status", "/-/healthy", "/metrics"])
                    paths = list(dict.fromkeys(paths))
                    probe_targets = [(service_port, request_path)
                                     for service_port in (candidate_ports if evaluation_mode == "AUTO_HTTP" else [config["workload_port"]])
                                     for request_path in paths]
                    last_mysql_error = None
                    while time.monotonic() < deadline:
                        for container in containers:
                            container.reload()
                            if container.status in {"exited", "dead"}:
                                logs = container.logs(tail=30).decode("utf-8", "replace")[-1200:]
                                exit_code = container.attrs.get("State", {}).get("ExitCode")
                                if evaluation_mode == "AUTO_HTTP" and exit_code == 0:
                                    # CLI/base images commonly exit successfully by default. If
                                    # they expose no running service, run the same image as a
                                    # shell-backed CPU/container workload instead of failing.
                                    evaluation_mode = "LIVE_CPU"
                                    source = "DOCKER_CPU_BENCHMARK"
                                    with db() as c:
                                        c.execute("UPDATE experiments SET source=? WHERE id=?", (source, experiment_id))
                                    for i, stopped in enumerate(list(containers)):
                                        try: stopped.remove(force=True)
                                        except docker.errors.DockerException: pass
                                        if stopped in active: active.remove(stopped)
                                        try:
                                            containers[i] = start_replica(i)
                                        except docker.errors.DockerException as exc:
                                            raise RuntimeError(f"{image_ref} exits by default and has no usable /bin/sh CPU worker. Choose Controlled simulation or configure its service protocol. {exc}") from exc
                                    return
                                raise RuntimeError(f"{strategy} container exited during startup (exit {container.attrs.get('State', {}).get('ExitCode')}). Container log: {logs}")
                        if all(c.status == "running" for c in containers):
                            if evaluation_mode in {"LIVE_CPU", "LIVE_CONTAINER"}:
                                return
                            if evaluation_mode == "LIVE_TCP":
                                async def tcp_ready(container):
                                    host, port = container_host_port(container)
                                    try:
                                        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=1.0)
                                        writer.close()
                                        await writer.wait_closed()
                                        return True
                                    except (OSError, asyncio.TimeoutError):
                                        return False
                                if all(await asyncio.gather(*(tcp_ready(c) for c in containers))):
                                    return
                            if evaluation_mode == "LIVE_MYSQL":
                                def check_mysql(container):
                                    conn = mysql.connector.connect(
                                        host=container_host_port(container)[0],
                                        port=config["workload_port"], user="root", password=mysql_password,
                                        database=mysql_database, connection_timeout=3)
                                    try:
                                        cur = conn.cursor()
                                        cur.execute("CREATE TABLE IF NOT EXISTS workload_probe (id BIGINT AUTO_INCREMENT PRIMARY KEY, value VARCHAR(64) NOT NULL)")
                                        conn.commit()
                                        cur.close()
                                    finally:
                                        conn.close()
                                checks = await asyncio.gather(*(asyncio.to_thread(check_mysql, c) for c in containers), return_exceptions=True)
                                if all(not isinstance(r, Exception) for r in checks):
                                    return
                                last_mysql_error = next((str(r) for r in checks if isinstance(r, Exception)), None)
                            else:
                                checks = await asyncio.gather(*(
                                    client.get(endpoint(c, service_port, request_path), timeout=0.75, follow_redirects=True)
                                    for service_port, request_path in probe_targets for c in containers
                                ), return_exceptions=True)
                                for target_index, (service_port, request_path) in enumerate(probe_targets):
                                    begin = target_index * len(containers)
                                    outcomes = checks[begin:begin + len(containers)]
                                    if all(not isinstance(r, Exception) and r.status_code < 400 for r in outcomes):
                                        runtime_http.update({"port": service_port, "path": request_path})
                                        return
                                # Unknown EXPOSE ports can belong to a raw TCP service.
                                # Try HTTP first, then select TCP once the service has had
                                # time to finish its normal startup.
                                if image_ports and time.monotonic() - startup_started >= 5:
                                    for service_port in image_ports:
                                        async def tcp_ready_at(container):
                                            host, published_port = container_host_port(container, service_port)
                                            try:
                                                reader, writer = await asyncio.wait_for(
                                                    asyncio.open_connection(host, published_port), timeout=1.0)
                                                writer.close()
                                                await writer.wait_closed()
                                                return True
                                            except (OSError, asyncio.TimeoutError):
                                                return False
                                        if all(await asyncio.gather(*(tcp_ready_at(c) for c in containers))):
                                            evaluation_mode = "LIVE_TCP"
                                            config["workload_port"] = service_port
                                            runtime_http.update({"port": service_port, "path": "/"})
                                            source = "DOCKER_WORKLOAD"
                                            return
                        await asyncio.sleep(1.0 if evaluation_mode == "AUTO_HTTP" else .5)
                        for c in containers:
                            c.reload()
                    if time.monotonic() >= workload_deadline:
                        raise RuntimeError(f"{image_ref} did not become ready within the selected {config['duration_seconds']} second total evaluation limit")
                    if evaluation_mode == "LIVE_MYSQL":
                        logs = " | ".join(c.logs(tail=20).decode("utf-8", "replace")[-500:] for c in containers)
                        raise RuntimeError(f"{strategy} MySQL image did not become ready on port {config['workload_port']} after {startup_timeout}s. Last connection error: {last_mysql_error or 'no MySQL response'}. Container logs: {logs}")
                    if evaluation_mode == "LIVE_TCP":
                        raise RuntimeError(f"{strategy} service image did not accept TCP connections on port {config['workload_port']} within {startup_timeout}s. Check the image, port, and required startup configuration.")
                    if evaluation_mode == "AUTO_HTTP":
                        if all(c.status == "running" for c in containers):
                            # Keep no-port workers useful: collect their real container metrics without claiming HTTP latency.
                            evaluation_mode = "LIVE_CONTAINER"
                            source = "DOCKER_CONTAINER_WORKLOAD"
                            with db() as c:
                                c.execute("UPDATE experiments SET source=? WHERE id=?", (source, experiment_id))
                            return
                        attempted_ports = ", ".join(str(port) for port in candidate_ports)
                        attempted_paths = ", ".join(paths)
                        raise RuntimeError(f"{strategy} image did not respond successfully to HTTP GET on detected/configured ports [{attempted_ports}] at paths [{attempted_paths}]. For a custom image, expose its HTTP port and provide a GET health path, or enter the port/path manually. Use Controlled simulation for non-HTTP or CPU-only images.")
                    raise RuntimeError(f"{strategy} workload image did not serve HTTP on port {config['workload_port']}{path}. Check that this GET endpoint is reachable without authentication, or use Controlled simulation.")

                try:
                    strategy_containers = [start_replica(i) for i in range(replica)]
                    await wait_ready(strategy_containers)
                    # Duration is the actual measurement window for this strategy. Work,
                    # Docker stats, and interval waits may not extend it by another full sample.
                    strategy_started_at = time.monotonic()
                    strategy_deadline = min(workload_deadline, time.monotonic() + strategy_duration)

                    for step in range(steps):
                        remaining = strategy_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        pct = min(1.0, (strategy_duration - remaining) / strategy_duration)
                        requested_rps = _workload_rps(config["workload"], pct)
                        request_count = 0 if evaluation_mode == "LIVE_CONTAINER" else max(1, round(requested_rps * min(interval, remaining)))
                        started = time.perf_counter()
                        latencies: list[float] = []
                        semaphore = asyncio.Semaphore(100)
                        cpu_samples = asyncio.gather(*(
                            asyncio.to_thread(_docker_container_cpu_percent, c) for c in strategy_containers
                        ))

                        async def send_request(index: int):
                            scheduled_at = started + index / max(requested_rps, 0.1)
                            wait = scheduled_at - time.perf_counter()
                            if wait > 0:
                                await asyncio.sleep(wait)
                            async with semaphore:
                                begin = time.perf_counter()
                                target_container = strategy_containers[index % len(strategy_containers)]
                                if evaluation_mode == "LIVE_MYSQL":
                                    def query_mysql():
                                        host, port = container_host_port(target_container)
                                        conn = mysql.connector.connect(host=host, port=port, user="root",
                                            password=mysql_password, database=mysql_database, connection_timeout=3)
                                        try:
                                            cur = conn.cursor()
                                            cur.execute("INSERT INTO workload_probe(value) VALUES(%s)", (strategy,))
                                            cur.execute("SELECT COUNT(*) FROM workload_probe")
                                            cur.fetchone()
                                            conn.commit()
                                            cur.close()
                                        finally:
                                            conn.close()
                                    await asyncio.to_thread(query_mysql)
                                elif evaluation_mode == "LIVE_CPU":
                                    def run_cpu_task():
                                        result = target_container.exec_run(
                                            ["sh", "-c", "i=0; while [ $i -lt 50000 ]; do i=$((i+1)); done"],
                                            stdout=True, stderr=True)
                                        if result.exit_code != 0:
                                            raise RuntimeError(f"CPU benchmark command exited with code {result.exit_code}")
                                    await asyncio.to_thread(run_cpu_task)
                                elif evaluation_mode == "LIVE_TCP":
                                    host, port = container_host_port(target_container)
                                    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=3.0)
                                    writer.close()
                                    await writer.wait_closed()
                                else:
                                    response = await client.get(endpoint(target_container))
                                    response.raise_for_status()
                                latencies.append((time.perf_counter() - begin) * 1000)

                        try:
                            await asyncio.wait_for(
                                asyncio.gather(
                                    asyncio.gather(*(send_request(i) for i in range(request_count))),
                                    cpu_samples,
                                ),
                                timeout=max(0.1, strategy_deadline - time.monotonic()),
                            )
                        except asyncio.TimeoutError:
                            if not cpu_vals:
                                raise RuntimeError(f"{strategy} workload exceeded its {strategy_duration:.1f} second measurement share before the first sample completed")
                            break
                        measured_cpu = await cpu_samples
                        elapsed = max(time.perf_counter() - started, interval)
                        rate = len(latencies) / elapsed

                        try:
                            stats = await asyncio.wait_for(
                                asyncio.gather(*(asyncio.to_thread(c.stats, stream=False) for c in strategy_containers)),
                                timeout=max(0.1, strategy_deadline - time.monotonic()),
                            )
                        except asyncio.TimeoutError:
                            # The measurement window is strict; don't turn a last stats call
                            # that crosses its deadline into a failed evaluation.
                            if cpu_vals:
                                break
                            raise RuntimeError(f"{strategy} could not collect its first Docker stats sample within the selected duration") from None
                        cpu = sum(measured_cpu) / len(measured_cpu)
                        memories = []
                        for s in stats:
                            mem = s.get("memory_stats", {})
                            usage = mem.get("usage", 0) - mem.get("stats", {}).get("cache", 0)
                            limit = mem.get("limit", 0)
                            memories.append(usage / limit * 100 if limit else 0.0)
                        memory = sum(memories) / len(memories)
                        ordered = sorted(latencies)
                        latency = (ordered[min(len(ordered) - 1, math.ceil(len(ordered) * .95) - 1)]
                                   if ordered else 0.0)
                        timestamp = now_iso()
                        measured_replicas = replica
                        desired, reason = choose_replicas(
                            strategy, cpu, latency, rates + [rate], replica,
                            config["min_replicas"], config["max_replicas"],
                            config["target_cpu"], config["target_latency"])
                        scaling = None
                        old_replica = replica
                        if desired != replica and step + 1 < steps and time.monotonic() + 2 < min(strategy_deadline, workload_deadline):
                            scaling = "SCALE_UP" if desired > replica else "SCALE_DOWN"
                            if desired > replica:
                                new_containers = [start_replica(i) for i in range(replica, desired)]
                                await wait_ready(new_containers)
                                strategy_containers.extend(new_containers)
                            else:
                                removed = strategy_containers[desired:]
                                strategy_containers = strategy_containers[:desired]
                                for container in removed:
                                    container.remove(force=True)
                                    if container in active: active.remove(container)
                            replica = desired
                            scaling_events += 1
                            with db() as c:
                                c.execute("INSERT INTO scaling_events(experiment_id,timestamp,strategy,previous_replicas,desired_replicas,reason,source) VALUES(?,?,?,?,?,?,?)",
                                          (experiment_id, timestamp, strategy, old_replica, desired, reason, source))

                        with db() as c:
                            c.execute("INSERT INTO samples(experiment_id,timestamp,cpu_percent,memory_percent,latency_ms,request_rate,replicas,scaling_event,source,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                      (experiment_id, timestamp, round(cpu, 2), round(memory, 2), round(latency, 2), round(rate, 3), measured_replicas, scaling, source,
                        f"{strategy} policy; independent {evaluation_mode} workload measured from {image_ref}"))
                        cpu_vals.append(cpu); mem_vals.append(memory); lat_vals.append(latency); rep_vals.append(measured_replicas); rates.append(rate)
                        if step + 1 < steps and time.monotonic() < strategy_deadline:
                            await asyncio.sleep(min(max(0.0, interval - elapsed), strategy_deadline - time.monotonic()))

                    if not cpu_vals:
                        raise RuntimeError(f"{strategy} workload produced no complete samples within its {strategy_duration:.1f} second measurement share")

                    row = {
                        "samples": len(cpu_vals), "avg_cpu_percent": round(sum(cpu_vals) / len(cpu_vals), 2),
                        "avg_memory_percent": round(sum(mem_vals) / len(mem_vals), 2),
                        "avg_latency_ms": round(sum(lat_vals) / len(lat_vals), 2),
                        "p95_latency_ms": round(sorted(lat_vals)[min(len(lat_vals) - 1, math.ceil(len(lat_vals) * .95) - 1)], 2),
                        "avg_replicas": round(sum(rep_vals) / len(rep_vals), 2), "max_replicas_used": max(rep_vals),
                        "scaling_events": scaling_events,
                        "measurement_duration_seconds": round(max(0.0, min(time.monotonic(), strategy_deadline) - strategy_started_at), 2),
                        "target_latency_ms": config["target_latency"], "source": source,
                        "target_cpu_percent": config["target_cpu"],
                        "latency_available": evaluation_mode != "LIVE_CONTAINER",
                        "workload_mode": evaluation_mode,
                    }
                    row["evaluation_score"] = evaluation_score(row, config["target_cpu"], config["target_latency"])
                    all_result[strategy] = row
                finally:
                    cleanup = list(strategy_containers)
                    if cleanup:
                        await asyncio.gather(*(
                            asyncio.to_thread(container.remove, force=True) for container in cleanup
                        ), return_exceptions=True)
                    for container in cleanup:
                        if container in active: active.remove(container)

        with db() as c:
            c.execute("UPDATE experiments SET status='COMPLETED', completed_at=?, results_json=? WHERE id=?",
                      (now_iso(), json.dumps(all_result), experiment_id))
    except Exception as exc:
        cleanup = list(active)
        if cleanup:
            await asyncio.gather(*(
                asyncio.to_thread(container.remove, force=True) for container in cleanup
            ), return_exceptions=True)
        active.clear()
        with db() as c:
            c.execute("UPDATE experiments SET status='FAILED', completed_at=?, results_json=? WHERE id=?",
                      (now_iso(), json.dumps({"error": str(exc) or type(exc).__name__}), experiment_id))
    finally:
        # A failed/cancelled strategy must never leave its evaluation containers behind.
        cleanup = list(active)
        if cleanup:
            await asyncio.gather(*(
                asyncio.to_thread(container.remove, force=True) for container in cleanup
            ), return_exceptions=True)
        if dc:
            dc.close()


@app.post("/api/v1/experiments", status_code=202)
async def create_experiment(payload: ExperimentCreate):
    request_started = time.monotonic()
    if not payload.strategies:
        raise HTTPException(422, "Select at least one scaling strategy")
    docker_available = False
    detected_exposed_ports: list[int] = []
    try:
        dc = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=3)
        docker_available = bool(dc.ping())
        try:
            image_config = dc.images.get(payload.image_ref).attrs.get("Config", {})
            detected_exposed_ports = sorted({
                int(key.split("/", 1)[0])
                for key in (image_config.get("ExposedPorts") or {})
                if key.split("/", 1)[0].isdigit()
            })
        except docker.errors.DockerException:
            # An unpulled image can still use a built-in name adapter or manual config.
            pass
        dc.close()
    except Exception:
        docker_available = False
    image_name = payload.image_ref.rsplit("/", 1)[-1].split("@", 1)[0].split(":", 1)[0].lower()
    cfg = payload.model_dump()
    if payload.evaluation_mode == "AUTO":
        if image_name in {"mysql", "mariadb"}:
            cfg["evaluation_mode"] = "LIVE_MYSQL"
            if cfg["workload_port"] == 80:
                cfg["workload_port"] = 3306
        elif image_name in _STANDARD_TCP_ADAPTERS:
            cfg["evaluation_mode"] = "LIVE_TCP"
            if cfg["workload_port"] == 80: cfg["workload_port"] = _STANDARD_TCP_ADAPTERS[image_name]
        elif image_name in _STANDARD_HTTP_ADAPTERS:
            cfg["evaluation_mode"] = "LIVE_HTTP"
            if cfg["workload_port"] == 80 and cfg["workload_path"] == "/":
                cfg["workload_port"], cfg["workload_path"] = _STANDARD_HTTP_ADAPTERS[image_name]
        elif image_name in {"ubuntu", "debian", "alpine", "python", "node", "eclipse-temurin"}:
            cfg["evaluation_mode"] = "LIVE_CPU"
        elif detected_exposed_ports:
            # Probe every image-declared port for HTTP first. If it is a raw TCP
            # service, the runtime adapter falls back to measured TCP connections.
            cfg["evaluation_mode"] = "AUTO_HTTP"
            cfg["workload_port"] = detected_exposed_ports[0]
        else:
            cfg["evaluation_mode"] = "AUTO_HTTP"
        if not docker_available:
            cfg["evaluation_mode"] = "SIMULATED"
    elif cfg["evaluation_mode"] == "LIVE_MYSQL" and cfg["workload_port"] == 80:
        # Make the common untouched HTTP default safe when users explicitly select SQL mode.
        cfg["workload_port"] = 3306
    if cfg["evaluation_mode"] in {"LIVE_HTTP", "LIVE_MYSQL", "LIVE_TCP", "LIVE_CPU", "LIVE_CONTAINER"} and not docker_available:
        raise HTTPException(503, "Live workload evaluation requires access to the Docker engine")
    use_docker = docker_available and cfg["evaluation_mode"] != "SIMULATED"
    src = ("DOCKER_CPU_BENCHMARK" if cfg["evaluation_mode"] == "LIVE_CPU" else
           "DOCKER_CONTAINER_WORKLOAD" if cfg["evaluation_mode"] == "LIVE_CONTAINER" else
           "DOCKER_WORKLOAD" if use_docker else "SIMULATED_WORKLOAD")
    with db() as c:
        registered = c.execute("SELECT id FROM images WHERE image_ref=?", (payload.image_ref,)).fetchone()
        if not registered:
            raise HTTPException(400, "Register the container image before creating an experiment")
        eid = str(uuid.uuid4())
        base_strategy = ",".join(cfg["strategies"])
        c.execute("INSERT INTO experiments(id,name,image_ref,strategy,workload,duration_seconds,min_replicas,max_replicas,target_cpu,target_latency,status,source,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (eid, cfg["name"], cfg["image_ref"], base_strategy, cfg["workload"], cfg["duration_seconds"],
                   cfg["min_replicas"], cfg["max_replicas"], cfg["target_cpu"], cfg["target_latency"],
                   "QUEUED", src, now_iso()))
    # Carry the request-start deadline into the background runner so queueing,
    # image inspection, startup, and all strategies share the selected wall time.
    cfg["_deadline_monotonic"] = request_started + cfg["duration_seconds"]
    if use_docker:
        asyncio.create_task(run_experiment_real(eid, cfg))
    else:
        asyncio.create_task(run_experiment(eid, cfg))
    msg = (f"Experiment queued in {cfg['evaluation_mode']} mode. Each strategy will run its own Docker workload; scaling and container metrics are measured during that run."
           if use_docker else
           "Experiment queued. Samples and strategy results will appear as they are collected.")
    return {"id": eid, "status": "QUEUED", "source": src, "message": msg}

@app.post("/api/v1/metrics/ingest", status_code=201)
def ingest_metric(payload: MetricIngest):
    if payload.experiment_id:
        with db() as c:
            if not c.execute("SELECT 1 FROM experiments WHERE id=?", (payload.experiment_id,)).fetchone():
                raise HTTPException(404, "Experiment not found")
    with db() as c:
        cur = c.execute("INSERT INTO samples(experiment_id,timestamp,cpu_percent,memory_percent,latency_ms,request_rate,replicas,source,note) VALUES(?,?,?,?,?,?,?,?,?)",
                         (payload.experiment_id, now_iso(), payload.cpu_percent, payload.memory_percent, payload.latency_ms, payload.request_rate, payload.replicas, payload.source, payload.note))
        return rowdict(c.execute("SELECT * FROM samples WHERE id=?", (cur.lastrowid,)).fetchone())

@app.get("/api/v1/metrics")
def list_metrics(experiment_id: Optional[str] = None, limit: int = Query(300, ge=1, le=2000)):
    with db() as c:
        if experiment_id:
            rows = c.execute("SELECT * FROM samples WHERE experiment_id=? ORDER BY id DESC LIMIT ?", (experiment_id, limit)).fetchall()
        else:
            rows = c.execute("SELECT * FROM samples ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return list(reversed([rowdict(r) for r in rows]))

@app.get("/api/v1/scaling-events")
def list_scaling_events(experiment_id: Optional[str] = None, limit: int = Query(100, ge=1, le=500)):
    with db() as c:
        if experiment_id:
            rows = c.execute("SELECT * FROM scaling_events WHERE experiment_id=? ORDER BY id DESC LIMIT ?", (experiment_id, limit)).fetchall()
        else:
            rows = c.execute("SELECT * FROM scaling_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [rowdict(r) for r in rows]

@app.get("/api/v1/experiments/{experiment_id}/compare")
def compare_experiment(experiment_id: str):
    with db() as c:
        row = c.execute("SELECT results_json,status,target_cpu,target_latency FROM experiments WHERE id=?", (experiment_id,)).fetchone()
    if not row: raise HTTPException(404, "Experiment not found")
    if row["status"] != "COMPLETED": return {"status": row["status"], "strategies": []}
    results = json.loads(row["results_json"])
    ranked = sorted([{"strategy": k, **v,
                      "target_cpu_percent": v.get("target_cpu_percent", row["target_cpu"]),
                      "evaluation_score": evaluation_score(v, v.get("target_cpu_percent", row["target_cpu"]),
                                                           v.get("target_latency_ms", row["target_latency"]))}
                     for k,v in results.items()], key=lambda x:x["evaluation_score"], reverse=True)
    derived_source = next(iter(results.values()), {}).get("source", "SIMULATED_WORKLOAD")
    return {"experiment_id": experiment_id, "status": row["status"], "source": derived_source,
            "score_formula": "40% CPU target efficiency + 40% latency target efficiency + 20% scaling stability; each component is bounded 0–100",
            "strategies": ranked}

@app.get("/api/v1/stream")
async def stream():
    async def events():
        last_id = 0
        while True:
            with db() as c:
                rows = c.execute("SELECT * FROM samples WHERE id>? ORDER BY id LIMIT 100", (last_id,)).fetchall()
            for r in rows:
                item = rowdict(r); last_id = item["id"]
                yield f"data: {json.dumps(item)}\n\n"
            if not rows:
                yield f"event: heartbeat\ndata: {json.dumps({'timestamp': now_iso()})}\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})

@app.get("/api/v1/host/metrics")
def host_metrics():
    return {"timestamp": now_iso(), "source": "OBSERVED_HOST", "cpu_percent": psutil.cpu_percent(interval=.1), "memory_percent": psutil.virtual_memory().percent, "logical_cpus": psutil.cpu_count(), "memory_total_bytes": psutil.virtual_memory().total}


@app.get("/api/v1/infrastructure/status")
def infrastructure_status():
    """Live status: Docker containers, Prometheus health, Grafana health."""
    import httpx
    containers = []
    docker_connected = False
    docker_error = None
    try:
        dc = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=5)
        dc.ping()
        for c in dc.containers.list():
            config_image = c.attrs.get("Config", {}).get("Image") or "unknown image"
            containers.append({
                "id": c.short_id,
                "name": c.name,
                # Resolving c.image can throw ImageNotFound for containers created from
                # BuildKit image IDs. Use the image reference stored on the container.
                "image": config_image,
                "status": c.status,
                "health": c.attrs.get("State", {}).get("Health", {}).get("Status", "none"),
            })
        docker_connected = True
        dc.close()
    except Exception as exc:
        docker_error = str(exc)

    prom_healthy = False
    if PROMETHEUS_URL:
        try:
            with httpx.Client(timeout=2.0) as hc:
                prom_healthy = hc.get(f"{PROMETHEUS_URL}/-/healthy").status_code == 200
        except Exception:
            pass

    grafana_internal = os.getenv("GRAFANA_URL", "http://grafana:3000")
    grafana_external = os.getenv("GRAFANA_EXTERNAL_URL", "http://localhost:3000")
    grafana_healthy = False
    try:
        with httpx.Client(timeout=2.0) as hc:
            grafana_healthy = hc.get(f"{grafana_internal}/api/health").status_code == 200
    except Exception:
        pass

    return {
        "timestamp": now_iso(),
        "docker":     {"connected": docker_connected, "containers": containers, "count": len(containers), "error": docker_error},
        "prometheus": {"configured": bool(PROMETHEUS_URL), "healthy": prom_healthy, "url": PROMETHEUS_URL or None},
        "grafana":    {"healthy": grafana_healthy, "external_url": grafana_external},
        "kubernetes": {"connected": _get_workload_replicas()[1] in ("kubernetes", "kubectl"),
                       "source": _get_workload_replicas()[1]},
    }


@app.get("/api/v1/infrastructure/recommendations")
def infrastructure_recommendations():
    """Evaluate live Prometheus metrics using the newest experiment's policy settings."""
    import httpx
    with db() as c:
        latest = c.execute(
            "SELECT id,name,strategy,min_replicas,max_replicas,target_cpu,target_latency,status,created_at "
            "FROM experiments ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        history_rows = c.execute(
            "SELECT request_rate FROM samples WHERE source='PROMETHEUS' "
            "ORDER BY id DESC LIMIT 12"
        ).fetchall()
    if latest:
        config = rowdict(latest)
        strategies = [s.strip().upper() for s in config["strategy"].split(",") if s.strip().upper() in STRATEGIES]
        mn, mx = int(config["min_replicas"]), int(config["max_replicas"])
        target_cpu, target_latency = float(config["target_cpu"]), float(config["target_latency"])
    else:
        config = None
        strategies, mn, mx, target_cpu, target_latency = list(STRATEGIES), 1, 20, 65.0, 250.0
    if not PROMETHEUS_URL:
        raise HTTPException(503, "Prometheus not configured")
    values: dict = {}
    try:
        with httpx.Client(timeout=3.0) as client:
            for key, query in PROMETHEUS_QUERIES.items():
                try:
                    r = client.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query})
                    r.raise_for_status()
                    result = r.json().get("data", {}).get("result", [])
                    nums = [float(item["value"][1]) for item in result
                            if len(item.get("value", [])) > 1
                            and item["value"][1] not in ("NaN", "+Inf", "-Inf")]
                    values[key] = round(sum(nums) / len(nums), 3) if nums else None
                except Exception:
                    values[key] = None
    except Exception as exc:
        raise HTTPException(502, f"Cannot reach Prometheus: {exc}")

    cpu     = values.get("cpu_percent")    or 0.0
    latency = values.get("p95_latency_ms") or 0.0
    rate    = values.get("request_rate")   or 0.0

    # Real workload replica count (K8s → kubectl → Docker workload → 1)
    replicas, replica_source = _get_workload_replicas()

    # Build rate history from rolling window for accurate TREND detection
    with _history_lock:
        history = list(_metric_history)
    rate_history = [float(row["request_rate"]) for row in reversed(history_rows)]
    rate_history.append(rate)  # include current live Prometheus reading

    recs: dict = {}
    for strategy in strategies:
        desired, reason = choose_replicas(
            strategy, cpu, latency, rate_history, replicas, mn, mx, target_cpu, target_latency)
        recs[strategy] = {
            "recommended_replicas": desired,
            "reason": reason,
            "current": replicas,
            "target_cpu": target_cpu,
            "target_latency": target_latency,
            "min_replicas": mn,
            "max_replicas": mx,
        }

    # Emit scaling events when recommendations change
    new_events = 0
    with _advisor_lock:
        for strategy, rec in recs.items():
            desired = rec["recommended_replicas"]
            advisor_key = f"{config['id'] if config else 'default'}:{strategy}"
            last_desired = _last_advisor_recs.get(advisor_key)
            if last_desired is not None and desired != last_desired:
                with db() as c:
                    c.execute(
                        "INSERT INTO scaling_events(experiment_id,timestamp,strategy,"
                        "previous_replicas,desired_replicas,reason,source) VALUES(?,?,?,?,?,?,?)",
                        (config["id"] if config else None, now_iso(), strategy, last_desired, desired,
                         rec["reason"], "PROMETHEUS_ADVISOR"),
                    )
                new_events += 1
            _last_advisor_recs[advisor_key] = desired

    return {
        "timestamp": now_iso(),
        "replica_source": replica_source,
        "metric_source": "PROMETHEUS",
        "latest_experiment": config,
        "policy_config": {"strategies": strategies, "min_replicas": mn, "max_replicas": mx,
                          "target_cpu": target_cpu, "target_latency": target_latency},
        "history_points": len(rate_history),
        "new_scaling_events": new_events,
        "current_metrics": {
            "cpu_percent":  round(cpu,     2),
            "latency_ms":   round(latency, 2),
            "request_rate": round(rate,    4),
            "containers":   replicas,
        },
        "recommendations": recs,
    }


PROMETHEUS_QUERIES = {
    "cpu_percent": '100 * sum(rate(container_cpu_usage_seconds_total{name!=""}[1m])) / scalar(machine_cpu_cores)',
    "memory_percent": '100 * sum(container_memory_working_set_bytes{name!=""}) / scalar(machine_memory_bytes)',
    "p95_latency_ms": 'histogram_quantile(0.95, sum(rate(http_request_duration_seconds_bucket[2m])) by (le)) * 1000',
    "request_rate": 'sum(rate(http_requests_total[1m]))',
    "running_containers": 'count(count by (name)(container_last_seen{name!=""}))',
    "network_rx_bytes": 'sum(rate(container_network_receive_bytes_total{name!=""}[1m]))',
    "network_tx_bytes": 'sum(rate(container_network_transmit_bytes_total{name!=""}[1m]))',
}

@app.get("/api/v1/prometheus/status")
def prometheus_status():
    return {"configured": bool(PROMETHEUS_URL), "base_url": PROMETHEUS_URL or None,
            "query_names": list(PROMETHEUS_QUERIES),
            "message": "Prometheus queries are enabled." if PROMETHEUS_URL else "Set PROMETHEUS_URL to enable live Prometheus queries. Metric names depend on your exporter/instrumentation."}

@app.get("/api/v1/prometheus/snapshot")
def prometheus_snapshot():
    """Query common Prometheus/node-exporter/Kubernetes/application metrics.

    Missing metric families are returned as null rather than fabricated. The queries are
    conventions, not universal names; adapt them to the metrics your exporters expose.
    """
    if not PROMETHEUS_URL:
        raise HTTPException(503, "Prometheus is not configured. Set PROMETHEUS_URL (for example http://localhost:9090) and restart the API.")
    import httpx
    values = {}
    missing = []
    try:
        with httpx.Client(timeout=3.0) as client:
            for key, query in PROMETHEUS_QUERIES.items():
                try:
                    response = client.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query})
                    response.raise_for_status()
                    body = response.json()
                    result = body.get("data", {}).get("result", [])
                    if not result:
                        values[key] = None
                        missing.append(key)
                        continue
                    # Aggregate queries should return one row; if not, average returned series.
                    nums = [float(item["value"][1]) for item in result if len(item.get("value", [])) > 1 and item["value"][1] not in ("NaN", "+Inf", "-Inf")]
                    values[key] = round(sum(nums) / len(nums), 3) if nums else None
                    if values[key] is None:
                        missing.append(key)
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    values[key] = None
                    missing.append(key)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not reach configured Prometheus endpoint: {exc}")
    return {"timestamp": now_iso(), "source": "PROMETHEUS", "status": "ok" if not missing else "partial",
            "values": values, "missing_metrics": missing,
            "note": "Null values mean the configured query returned no usable sample. Verify exporter names and scrape targets; values are never filled with mock numbers."}
