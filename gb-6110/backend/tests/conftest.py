import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DB_PATH = os.path.join(tempfile.gettempdir(), f"gb6110-test-{os.getpid()}.db")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)

os.environ.setdefault("DATABASE_URL", f"sqlite:///{DB_PATH}?check_same_thread=false")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("DEMO_PASSWORD", "test-pass")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:1/0")  # Unreachable; controllers tolerate it.
