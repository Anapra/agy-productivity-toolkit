"""Test package initialization: enforce isolation before any test module imports agy_toolkit."""
from tests._isolation import ensure_test_isolation

ensure_test_isolation()
